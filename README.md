# Millhand

> ## ⚠️ Privacy notice — read first
>
> Job-search activity is sensitive. If you are currently employed, your employer should not be able to see that you are evaluating other roles.
>
> This repository is a **public template**. The cloud automation refuses to run on the template itself (no-ops silently) and refuses to run on any public copy of it (hard-stops with a privacy warning). Real runs only happen in **private copies** created via GitHub's "Use this template" button. Workflow run history, commit log, and schedule cadence stay scoped to your private copy and are invisible to anyone but you.
>
> No user data is committed to this repository. All runtime state lives in GitHub Actions Cache (per-copy, invisible) and per-run Artifacts (downloadable from your private copy's Actions tab).
>
> Running the pipeline **locally** has no such concern — nothing about your search goes to GitHub. Either way, each evaluation (and each tailored résumé, cover letter or application your agent prepares) sends your profile and résumé text to the AI provider you choose, which on a free tier may keep it or train on it ([OpenCode's free models](#opencodes-free-models-and-your-data) included); a model you run yourself (a local [Ollama](https://ollama.com), or your own endpoint) keeps it on your machine.

## Using this template

This repo is set up to be cloned into your own private copy. The public template stays as code/docs only.

### Create your private copy

1. On this repository's GitHub page, click **Use this template → Create a new repository**.
2. **Set Owner to your account, give it a name (e.g. `job-search-private`), and check "Private".**
3. Click **Create repository from template**.

GitHub creates a standalone private repo with the same files. It's *not* listed as a fork of this template, so there's no cross-reference and no fork-network visibility back to your account.

> **Watch the Actions budget — it is per account, not per repository.** The Actions Free plan gives **2,000 Linux minutes a month** for private repositories, shared by everything private under your account, so every copy of this template you make there draws on the same pool; when it runs out, GitHub stops creating workflow runs at all. What a copy spends depends on the model its evaluations are paced to and on how many roles it evaluates, so it is a number to check, not a fixed count of copies: the digest after each run quotes that copy's minutes and monthly projection, and with more than one copy under the account you add their projections together. The measured figures are in [Running it for free](#running-it-for-free).

### Configure your private copy

This section is for the **cloud** automation. You need to (a) get your profile + API key into the repo's **GitHub secrets**, and (b) **enable Actions**. The guided wizard does (a) for you; there's also a manual path. Running locally only? Skip this section: the [Quickstart](#quickstart) is all you need, and needs no GitHub CLI.

**First, clone your private copy and install locally** (the wizard runs on your machine and pushes secrets to this repo):

```bash
git clone <your-private-copy-url>
cd <your-private-copy>
./setup.sh
```

On Windows, run these in **Git Bash**, the bash that [Git for Windows](https://git-scm.com/download/win) installs (open it from the Start menu). `setup.sh` is the same script macOS and Linux run; there is no PowerShell version. [Requirements](#requirements) lists what to install first.

Setup ends by printing the next step for your machine: this wizard when the GitHub CLI is installed and signed in, `node setup-profile.mjs` when it is not.

#### Option A — guided wizard (recommended)

1. Install the [GitHub CLI](https://cli.github.com) and run `gh auth login`. The wizard uses it to write secrets, so without it the wizard walks every step and then cannot save anything.
2. From inside your private copy, run `./run-ui.sh` (in Git Bash on Windows), open http://localhost:8000, and click **⚙ Setup**.
3. Walk through the wizard (resume → about → roles/comp → search settings → optional narrative → provider + API key + [daily digest](#the-daily-digest) → local settings, including your [agent CLI](#choosing-an-agent-cli) and [submit policy](#applying-to-jobs) → review). The local settings step has its own **Save to .env** button: press it if you change anything there. On submit it generates your profile and writes every required secret to *this* repo. It refuses to write to a public repo.

See [Guided onboarding](#guided-onboarding-onboard) below and the [QUICKSTART setup steps](QUICKSTART.md#step-2--create-your-profile) for the full walkthrough.

#### Option B — set the secrets by hand

First create your profile in the terminal with `node setup-profile.mjs` ([QUICKSTART Step 2, Option B](QUICKSTART.md#option-b--terminal-prompts) — the same command a local-only setup uses). That writes `cv.md`, `profile.yml`, `_profile.md`, and `search.yml`, but **not** `resumes/resume.txt` — create that yourself from your resume's plain text (e.g. `.venv/bin/python -m pipeline.resume_text resumes/resume.docx > resumes/resume.txt` — `.venv/Scripts/python.exe` on Windows, in Git Bash — or copy-paste the text into the file). Then in your private copy on github.com go to **Settings → Secrets and variables → Actions → New repository secret** and add one base64-encoded secret per file:

   | Secret | File to encode |
   |--------|----------------|
   | `CV_MD_B64` | `career-ops/cv.md` |
   | `PROFILE_YML_B64` | `career-ops/config/profile.yml` |
   | `SEARCH_CONFIG_B64` | `config/search.yml` |
   | `RESUME_TXT_B64` | `resumes/resume.txt` (the file you created above) |
   | `PROFILE_MD_B64` *(optional)* | `career-ops/modes/_profile.md` |
   | `ARTICLE_DIGEST_B64` *(optional)* | `career-ops/article-digest.md` |
   | `PROFILE_MASTER_B64` *(optional)* | your living `PROFILE.md` → decoded to `career-ops/PROFILE.md` |

   Plus at least one LLM API key secret: `GEMINI_API_KEY` (free tier) / `GROQ_API_KEY` / `DEEPINFRA_API_KEY` / `OPENROUTER_API_KEY` / `DEEPSEEK_API_KEY` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY`.

   **Encoding a file to base64** (paste the output as the secret value) — use the command for your OS:

   ```bash
   # Linux, and Windows in Git Bash (both GNU coreutils base64). On Windows, do NOT
   # use `certutil -encode` instead: it wraps the output in
   # -----BEGIN CERTIFICATE----- lines that aren't valid base64 and break the run.
   base64 -w0 career-ops/cv.md
   ```
   ```bash
   # macOS (BSD base64 has no -w; strip newlines instead)
   base64 -i career-ops/cv.md | tr -d '\n'
   ```

   This manual path is easy to get wrong (the encoding footgun above is the usual cause of a skipped pipeline run). The **guided wizard (Option A) encodes everything correctly for you** — prefer it unless you specifically need the manual route.

#### Then, either way

1. **Actions tab → "I understand my workflows, go ahead and enable them".**
2. **Actions → Daily Job Pipeline → Run workflow** to do a test run before the scheduled cron fires. It runs every configured search pass (including any easy-apply pass) in one go.
3. **Read results**: Actions tab → open the run → download the `pipeline-output-*` artifact, or use the local UI's **↻ Refresh** button to pull it without leaving the browser.
   The artifact holds **that run's** new reports plus the current tracker — not the whole report history, which would grow every artifact without bound and eventually exhaust your account's Actions storage quota (an exhausted quota stops GitHub creating workflow runs at all). Refresh merges each run's reports into your local `career-ops/`, so the accumulated history builds up there; the cloud's own copy lives in the Actions cache. It also holds the job descriptions of that run's roles scored 4.0 or higher and of your best open ones, up to 300 (`jds/`, named by a hash of the posting's link), which Refresh and Push keep in each role's apply kit so a résumé, cover letter or interview prep can read the posting, never replacing one already there. Beside them is where the employer's own site lists each Indeed role. A description is the posting's own public text, but verbatim, so it can name a recruiter. Only the newest successful run is pulled: a day you don't Refresh leaves that day's descriptions behind, and Export Reports does not carry them.

### Pulling updates from the template later

Your private copy starts as a snapshot — it doesn't auto-track changes to this template. To pull updates:

```bash
git clone <your-private-copy-url>
cd <your-private-copy>
git remote add template <this-template-url>
git fetch template
git merge --allow-unrelated-histories template/main   # first update only; harmless after
git push
```

Conflicts only happen if you've edited the same files locally — your data lives in cache/secrets/artifacts, not in tracked files.

The **Update from Template** workflow (every Monday, if you ticked the wizard's weekly box) does the same merge for you.

**When an update changes a workflow file.** GitHub doesn't let the **Update from Template** workflow change files in `.github/workflows`. When an update includes one, the run fails, names the files and updates nothing, and so does every weekly run after it, until you do one of these:

- **Update from your computer.** In your copy's folder, run:

  ```bash
  git pull
  git fetch https://github.com/FrameAutomata/Millhand.git main
  git merge --no-edit --allow-unrelated-histories FETCH_HEAD
  git push
  ```

  If git says your local changes to `package-lock.json` would be overwritten, an older setup changed that file: run `git checkout package-lock.json` once, then all four commands again.
- **Give the workflow a token**, and updates like this go through by themselves from then on. On GitHub, open your account's **Settings → Developer settings → Personal access tokens → Fine-grained tokens** and generate one for your copy only (**Only select repositories**), with **Contents** and **Workflows** both set to **Read and write**. Save it in your copy as the repository secret `TEMPLATE_UPDATE_TOKEN` (**Settings → Secrets and variables → Actions**). Once it expires, every run of the workflow fails until you save a new one or delete the secret.

### For maintainers of this template

If you're maintaining this template (rather than using it for a job search), no action needed — the cron triggers fire here too, but the `preflight` job detects `is_template: true` via the GitHub API and exits cleanly with `should_run=false`. The Actions tab stays clean.

A local, fully automated pipeline that runs the complete job-search loop end to end:

1. **Scrape** — [JobSpy](https://github.com/speedyapply/JobSpy) pulls postings from Indeed and LinkedIn into `output/jobs.csv`. These are the only two supported boards: Glassdoor and ZipRecruiter sit behind a Cloudflare wall that 403s every scripted request (zero rows contributed), and Google Jobs drops connections mid-response in a way that crashes JobSpy's scraper. Unsupported sites in a config are stripped at load time with a warning. A third source, [the career-ops Map](#the-career-ops-map-a-third-source-off-by-default), can be turned on.
2. **Filter** — keywords are extracted *from your resume* (YAKE statistical extraction — works for nursing, marketing, trades, finance, tech, any field). Each job is scored by keyword + target-title matches; negative titles hard-exclude. Output: `output/filtered_jobs.csv`.
3. **Screen** *(opt-in)* — for jobs that survived the filter, runs an HTTP liveness check (drops expired/filled postings), backfills each LinkedIn description via LinkedIn's public guest job-posting endpoint (reliable full JD, so `linkedin_fetch_description: false` is safe at scrape time), and dedupes against `scan-history.tsv` *before* the fetch so previously-seen URLs cost nothing.
4. **Bridge** — surviving postings are appended to [career-ops](https://github.com/career-ops-hq/career-ops)'s `data/pipeline.md` queue. Second dedup pass against scan-history, pipeline.md, and `company::role` pairs in applications.md. Two openings with one title are both kept when each states its own requisition id; anything else left out as a repeat is named in the log.
5. **Batch prep** — writes the evaluation queue (`batch/batch-input.tsv`) and caches job descriptions (`batch/jds/{id}.txt`) for the evaluator.

Evaluation has two paths, pick whichever fits:
- `--batch` — interactive agent CLI (whichever you picked — see [Choosing an agent CLI](#choosing-an-agent-cli); free options first). Generates PDFs, can WebSearch in real time.
- `--evaluate-batch` — synchronous parallel API calls (auto-detects Gemini / Groq / DeepInfra / OpenRouter / DeepSeek / OpenAI / Anthropic / Ollama). Immediate results. Used by the cloud workflows. On your own machine it can also [run on your Claude plan](#using-your-claude-plan-instead-of-an-api-key), with no API key.

## Quickstart

The same commands on every platform. On **Windows**, install [Git for Windows](https://git-scm.com/download/win), [Python 3.12](https://www.python.org/downloads/) and [Node.js 22.19+](https://nodejs.org) first, then run them in **Git Bash** (Start menu), which Git for Windows installs. Windows runs the same bash scripts as macOS and Linux rather than a PowerShell copy of them, so it gets every fix the moment they do. (WSL works too, being Linux, but you don't need it.)

```bash
git clone <this repo>
cd Millhand
./setup.sh                   # creates venv, installs deps (incl. UI), clones career-ops, copies example configs
node setup-profile.mjs       # generate your profile from your resume (no GitHub CLI needed)
# setup-profile.mjs writes config/search.yml; tweak it if you like, then pick an evaluation mode:
./run.sh --batch             # interactive CLI agent (BATCH_CLI; free OpenCode by default)
./run.sh --evaluate-batch    # API-driven (free Gemini if GEMINI_API_KEY set in .env)
```

Profile setup is required before the first run — it produces your CV, candidate profile, and `searches:` config from your resume. Which route depends on where the pipeline will run:

- **Locally only:** `node setup-profile.mjs`, above. It needs no GitHub CLI, and `run.sh` starts it for you on a first run with no profile.
- **In the cloud too:** the browser **⚙ Setup** wizard ([Guided onboarding](#guided-onboarding-onboard)), which generates the same profile and also writes the GitHub secrets cloud runs need. It uses the GitHub CLI to write them, so install [`gh`](https://cli.github.com) and run `gh auth login` first; without it the wizard cannot save.

`setup.sh` ends by printing whichever of the two fits your machine, or the run line when a profile already exists. For `--evaluate-batch`, put at least one LLM API key in `.env` (e.g. `GEMINI_API_KEY=...`).

For unattended cloud runs, see [Using this template](#using-this-template) above. See [QUICKSTART.md](QUICKSTART.md) for a detailed walkthrough.

## Configuration

**`config/search.yml`** — search terms, sites, location, filter rules, and optional screen settings.

**`.env`** — paths and overrides:

| Variable | Default | Purpose |
|----------|---------|---------|
| `CAREER_OPS_PATH` | `./career-ops` | Path to career-ops directory |
| `RESUME_PATH` | auto-detected | Path to your resume (Markdown / DOCX / ODT / PDF). Unset → auto-discovers `resumes/resume.{md,pdf,docx,odt}`, Markdown first |
| `SEARCH_CONFIG` | `config/search.yml` | Path to search config |
| `BATCH_CLI` | `opencode` | The agent CLI that applies for you and runs `--batch`. See [Choosing an agent CLI](#choosing-an-agent-cli); `python -m pipeline.agent_cli --list` prints the ids, tiers and what's installed. |
| `AGENT_MODEL` | per-CLI | Model the agent CLI starts with, in `--batch` and in the commands the UI's career skills give you (not in a session you start yourself). Unset, each CLI uses its own default — except `gemini`, which gets a model with a workable free-tier quota. With `opencode`, [choose one](#opencodes-free-models-and-your-data): its default can be a free model that keeps or trains on your CV. |
| `HANDOFF_SUBMIT_POLICY` | `stop-before-submit` | What the browser agent does at the Submit button. See [Applying to jobs](#applying-to-jobs). |
| `BATCH_PROVIDER` | auto-detect | LLM provider for `--evaluate-batch` (overrides auto-detection) |
| `BATCH_MODEL` | per-provider default | Model override for `--evaluate-batch` |
| `OLLAMA_MODEL` | unset | Older, `--batch`-only name for the agent CLI's model (e.g. `llama3.1:70b` against a local Ollama server). When set it wins over `AGENT_MODEL` on that path; unset, `--batch` takes `AGENT_MODEL`, else whatever the registry or the CLI itself would start on. |
| `GEMINI_API_KEY` / `GROQ_API_KEY` / `DEEPINFRA_API_KEY` / `OPENROUTER_API_KEY` / `DEEPSEEK_API_KEY` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` | — | LLM provider keys. Auto-detect order: Gemini → Groq → DeepInfra → OpenRouter → DeepSeek → OpenAI → Anthropic. See [QUICKSTART](QUICKSTART.md#which-provider-should-i-pick) for picking one. |
| `OPENAI_BASE_URL` | OpenAI's default | Escape hatch — point the `openai` provider at any OpenAI-compatible endpoint. |
| `SKILL_PATH_DEFAULT` | `ask` | Default path for career-ops skills run from the UI: `ask` (choose each time), `api`, or `cli`. |
| `UI_LAN` / `UI_PASSWORD` / `UI_ALLOWED_HOSTS` | off | Serve the triage UI to your home network. See [Triaging from your phone](#triaging-from-your-phone-lan-mode). |
| `DIGEST_*` | — | Where the daily digest is delivered and how much of it. See [The daily digest](#the-daily-digest). In the cloud these are repository secrets and variables, not `.env`. |

## The career-ops Map: a third source, off by default

career-ops keeps an index of jobs posted on employers' own hiring pages. Millhand
can search it beside LinkedIn and Indeed. To turn it on, tick **Also search the
career-ops Map** on the Setup wizard's Search step, or set it in `config/search.yml`:

```yaml
career_ops_map:
  enabled: true
  per_company: 5      # most jobs used from one employer in a run
```

**What is sent.** Each run sends your job titles (`target_titles`), your country
and a date to career-ops' server. Your résumé, name and city are never sent.

**What is kept.** The Map can only be narrowed to a country, so Millhand does the rest:

- **Place:** a job is kept when its town is within a search's `distance` of its
  `location`. A remote search takes the jobs marked remote.
- **Date:** the employer's posting date must be within your longest `hours_old`, or
  the last 7 days if that is longer, because the Map runs a few days behind.
- **Employer:** at most `per_company` jobs per employer are used in a run, so one
  large hospital group cannot fill the list. The others wait for the next runs.

The Map has no descriptions, so each one is read from the employer's page. A job
whose description cannot be read is tried on three runs, then named in the log. It
is never scored without one.

The scrape log and the daily digest say how many jobs the Map brought that were not
on LinkedIn, Indeed or your board already. After a week or two, that number tells
you whether it is worth keeping on.

It needs Node.js and a career-ops from December 2026 or later. The cloud run has
both. To update your own copy: `cd career-ops && git pull && npm install --ignore-scripts`.
The liveness re-check cannot check employers' own pages, so open an older Map job
before you apply. A browser agent finds these in `next-roles-other.jsonl`.

## Screening (opt-in)

Add a `screen:` block to `config/search.yml` to drop dead postings and backfill missing descriptions before bridge:

```yaml
screen:
  liveness: true           # drop 404/410 and "position filled" pages
  liveness_timeout: 8      # seconds per request
```

What the screen step does when `liveness: true`:
- **Pre-screen dedup**: drops URLs already in `scan-history.tsv` / `pipeline.md` / `applications.md` *before* fetching. With 100-result scrapes on a daily cadence ~80% of rows are repeats — this is the biggest cost saving.
- **Liveness check**: HTTP GET per remaining URL; drops 404/410, "no longer available" / "position filled" pages, listing pages, etc.
- **Description backfill**: extracts the JD from the same fetched page (LinkedIn / Indeed selectors + `<body>` fallback). Lets you set `linkedin_fetch_description: false` and skip thousands of sequential per-job fetches during scrape.
- **Dead URL recording**: URLs that fail liveness get written to `scan-history.tsv` with status `screened-dead` so future runs skip them at the pre-screen step too. `scan-history.tsv` has four statuses in all: `added`, `screened-dead`, `screened-offsite` for a row a remote search pass returned whose description is plainly on-site somewhere else, and `repeat` for a posting with the same company and title as a role on your board. The first two are permanent. `screened-offsite` expires after 60 days, so widening your locations later can bring those roles back. A `repeat` is skipped for 14 days at most, and only while your board has that role and the re-check has not closed it.

When `liveness: false` the screen stage is a no-op (no dedup, no fetches, no backfill — bridge still does its own dedup pass).

## Using your Claude plan instead of an API key

If you pay for Claude (Pro, Max or Team), Millhand can ask [Claude Code](https://claude.com/claude-code) for its evaluations, tailored résumés and cover letters, on the plan that command is signed in with. Install it, run `claude` once and sign in, then set one of these in `.env` (or pick **claude-code** in ⚙ Setup → Local settings):

```bash
TAILOR_PROVIDER=claude-code   # tailored résumés only; everything else stays on your API provider
BATCH_PROVIDER=claude-code    # evaluations, cover letters and interview prep too
./run.sh --evaluate-batch --batch-provider claude-code --batch-model claude-sonnet-5-6   # one run, nothing saved
```

What to expect:

- **It draws on your plan's usage limit**, the same one your own Claude sessions use. Two calls run at a time, each given up to 10 minutes (`LLM_TIMEOUT`). A run stops at the limit, leaves the rest queued and says when it resets.
- **It never bills an API key.** Keys and `ANTHROPIC_*` settings are kept out of the command's environment, and a `claude` signed in any other way than with a plan is refused. If a call reports that it used usage credits (paid, beyond your plan), its answer is kept and nothing more is sent.
- **Only on your own machine.** It is never auto-detected, and the cloud workflows and a hosted board can't use it.
- **The default model is `claude-opus-5-6`**, meant for a few roles. To evaluate a whole day's scrape, set `BATCH_MODEL=claude-sonnet-5-6`. If `BATCH_MODEL` or `TAILOR_MODEL` still names another provider's model, change or clear it (in ⚙ Setup, the model box).
- **What is sent:** your profile and the posting, as with any provider, and Claude Code adds your account's email address, which it offers no way to turn off. A consumer plan's data terms are not the API's, so check your Claude privacy settings.

## A second look at your top roles

The evaluator is a good filter and a weak tie-breaker: scores bunch, and the order at the top is what you act on. `second_look` reads your best pending roles again, one call each, **without showing the model the first score or report**, and then says what order to apply in:

```bash
.venv/bin/python -m pipeline.second_look                          # 25 roles scoring 4.0 or more
.venv/bin/python -m pipeline.second_look --provider claude-code   # on your Claude plan (above)
.venv/bin/python -m pipeline.second_look --limit 10 --min-score 4.5 --force
```

(On Windows, in Git Bash: `.venv/Scripts/python -m pipeline.second_look`.)

- **It runs only when you run it**, on your own machine, and never changes the tracker or its scores.
- **Which model:** without `--provider` it uses the one your evaluations use, which is the model that scored these roles the first time. Name a stronger one with `--provider` or `--model`. On a plan it makes up to one call per role plus one for the order.
- **The result** is a dated file under `output/second-look/`: the order to apply in, each role's score, verdict, evidence, hard stops and what to check first, and where it disagrees with the first evaluation. The terminal shows no scores or order, so you can pick your own favourites before you open it.
- **It needs each posting's description**: one an apply kit saved, one batch prep cached, or one read from LinkedIn or Indeed on the spot. A role with none is listed as not judged; one whose posting has closed is usually one.
- **Run it again** to judge only what is new or was re-evaluated. That is also how a run stopped by a plan limit carries on. `--force` judges everything again, which is also how to have a different model judge roles already judged.

## Evaluation flags

```bash
./run.sh --batch                               # interactive: agent CLI per BATCH_CLI (default: opencode)
./run.sh --evaluate-batch                      # sync API: auto-detected provider, ~3 parallel workers
./run.sh --evaluate-batch --batch-provider gemini --batch-concurrency 5
```

`--batch` is the interactive CLI agent path; `--evaluate-batch` is the synchronous API path. They aren't mutually exclusive — `--batch` runs after the pipeline.

Three flags (mutually exclusive) select a subset of the `searches:` in your config:

- `--only-pass "name1,name2"` — explicit case-insensitive match on the `name:` field. Errors loudly on no match (typo protection).
- `--easy-apply-only` — only passes with `easy_apply: true`. No-ops cleanly if none configured.
- `--no-easy-apply` — only passes without `easy_apply: true`.

These flags are for ad-hoc local runs; the daily cloud workflow runs **every** pass once a day with no selection flag. Pass `name:` values can be anything you like — when you do use selection, it routes by the `easy_apply` JobSpy field, not the name.

## Skipping steps

```bash
./run.sh --skip-scrape         # reuse output/jobs.csv
./run.sh --skip-filter         # reuse output/filtered_jobs.csv
./run.sh --skip-screen         # skip liveness + description backfill (skips pre-screen dedup too)
./run.sh --skip-bridge         # don't push to career-ops
./run.sh --skip-batch-prep     # don't update the evaluation queue

# Re-run only evaluation on an existing queue
./run.sh --skip-scrape --skip-filter --skip-screen --skip-bridge --skip-batch-prep --evaluate-batch
```

> **`--skip-scrape` can hand you an empty file.** A scrape that returns zero rows
> truncates `output/jobs.csv` rather than leaving the previous run's rows behind to
> be re-processed as today's results. JobSpy swallows rate-limit responses
> (403/429/999) and returns an empty result instead of raising, so a throttled
> overnight run produces the same 0-byte `jobs.csv` as a genuine zero-result day,
> and the run exits 0 either way. If a re-drive comes back with nothing, check the
> size of `output/jobs.csv` before adjusting your filters — and to tell the two
> apart, scroll up in the same run log: JobSpy logs the refusal itself, e.g.
> `429 Response - Blocked by LinkedIn for too many requests` or Indeed's
> `responded with status code: 403`. Filters are worth touching only if neither
> appears. The same caveat applies to `--skip-filter` and `output/filtered_jobs.csv`,
> which is truncated whenever nothing survives the filter.

## Applying to jobs

The pipeline finds and evaluates roles. **It never submits an application.**

**An agent never applies on LinkedIn or Indeed** (see [why](#why-linkedin-and-indeed-are-by-hand)),
**or on a form known to check for bots**, which includes Greenhouse, Ashby, Lever,
Workable, SmartRecruiters, BambooHR and Breezy. The check is usually hidden, so an
agent can't tell it has met one. Those roles are yours to send, from the
[apply kit](#applying-by-hand-the-apply-kit). For the roles an
agent can take, the pipeline builds a *work-order* — one file per site, holding that
site's best-scoring roles with the posting link, the score and (with
`--handoff-tailor`) a tailored résumé — for a browser agent that works through them
in *your* logged-in browser:

```bash
./run.sh --skip-scrape --skip-filter --handoff        # or the UI's 🤝 Hand off button
```

The files land in `output/handoff/` (`HANDOFF_OUT_DIR`): one session per site, such as
`next-roles-other.jsonl`, plus a `HANDOFF-README.md` the agent follows and a
`PROFILE.md` it keeps growing as it learns your answers.

Each build looks for the employer's own posting of your best 25 roles found on LinkedIn
or Indeed that it hasn't looked up in the last 3 days (more with a larger
`--handoff-limit`), from the employers' public job lists
and, for Indeed, the link the posting gives. It takes a minute or so, uses no AI and
needs Node.js. The agent gets that link only when the title and description show it is
the same job, its form isn't known to check for bots, neither the site's terms nor the
posting turns automation away, and it isn't a contract role or a recruiter's posting
that doesn't name the employer. The build says how many it found, and how many it left
for you. On a site nobody has looked at yet, an agent that sees a login or any sign of a
bot check stops, and hands the role back to you.

### Why LinkedIn and Indeed are by hand

Both forbid automating an application, and neither makes an exception for a form an
agent fills in and you then submit (both read on 27 December 2026):

- LinkedIn's [User Agreement](https://www.linkedin.com/legal/user-agreement), section
  8.2, says you may not "Use bots or other unauthorized automated methods to access
  the Services".
- Indeed's [Terms](https://www.indeed.com/legal), section A.3.5: "Use of any
  automation, scripting, or bots to automate the Indeed Apply process outside of
  Indeed's official vendors and tooling is prohibited."

An agent works in your own logged-in browser, so it is your account that would be at
risk. No setting changes this: 🤝 Hand off, the Apply assistant and the work-orders
never send one there, and `HANDOFF_SUBMIT_POLICY=submit-easy-apply`, which
only ever submitted on those two sites, now means the default.

### Employers you never apply to

List them under `filter:` in `config/search.yml` (and update the `SEARCH_CONFIG_B64`
secret, so the daily run follows it too):

```yaml
filter:
  never_apply:
    - "Example Bank"      # also covers "Example Bank, N.A."
```

Their jobs are dropped before they are scored. A role of theirs that is already on
your board stays there, tagged **Never apply**, and is left out of the work-orders,
the daily digest, and the cover-letter and résumé runs. The board won't build a kit
or a hand-off prompt for it. Only the company name is checked, so a recruiter who
doesn't name the employer still gets through.

### Remote jobs in another country

A job board may show a role as remote when the employer only takes people in another
country. Once Millhand has found the employer's own posting, it reads where that says
the job is. If that is certainly a country you don't search in, the role is tagged on
your board and nothing is prepared for it. If there is any doubt, such as "US or
Canada" or just "London", the role stays.

It goes by your search settings, so add a search for a country to get its roles back.

### Which roles you should apply to by hand

LinkedIn and Indeed both ban automated applications, so it helps to know where else
a role can be applied to. This command looks up your best open roles at their
employers and says how each one should be handled:

```bash
python -m pipeline.apply_mode              # the best 25; --limit 0 for all of them
```

It opens no application form, fills nothing in and sends nothing. Each role gets one
answer, always the most cautious that fits:

| Answer | When |
|---|---|
| **ask** | It looks like a recruiter's posting that doesn't name the employer, or a contract role, or it mentions an employer on your never-apply list. |
| **packet** | Apply by hand. The role is only on LinkedIn or Indeed, or it isn't certain that the employer's posting is the same job, or the posting or the employer's site turns automation away, or the site checks for bots, wants a login, or hasn't been looked at. |
| **review** | An agent could fill in the form for you to approve. |

Expect mostly packets: the common hiring systems (Greenhouse, Ashby, Lever, Workable,
Workday) all check for bots or want an account. The list, with names and links, goes
to `output/apply-modes/`. The terminal shows counts only.

It needs Node.js and career-ops, and asks Indeed and the employers' public job lists.
The work-orders are less strict: they give an agent the employers' sites that want a
login, or that nobody has looked at, too. For a role marked **packet**, use its apply
kit and not 🤝 Hand off.

### Have a form filled in for you (Greenhouse)

This fills in one role's application form in a browser of its own, shows you every
answer and a picture of the form, and sends it only when you approve it, unless you
switch [Auto](#auto-send-the-ones-that-need-nothing-from-you) on. Install its browser
part once, in the venv: `pip install -r requirements-forms.txt`.

On the board, open a role and press **✍ Fill in the form**. The card asks you what only
you can answer, then shows the form as it will be sent. **Approve and send** sends
exactly that, once, and you can take it back until it is its turn. **⏸ Stop
applications**, at the top of the board, holds all of them. Applications waiting for you
are in the board's **📋 Ready** list too. The same from a terminal:

```bash
python -m pipeline.apply_form 123           # 123 is the role's number on the board
python -m pipeline.apply_form list          # what was filled in and sent
python -m pipeline.apply_form stop          # nothing is filled in or sent until `resume`
```

So far it knows Greenhouse's forms. It uses your profile, your usual answers (below), the
answers you have approved, and the kit's drafts, which wait for your yes. It asks you the
rest, and shows you in full anything the form has you agree to. Run it where your board's
data and LibreOffice are. Building the kit first can use a few AI calls.

**Answer the usual questions once.** Most forms ask the same things: whether you can work
in the country and need a visa, where you live, whether you'd move or can come to the
office, whether you worked there before, what pay you want and when you could start. Also
whether a non-compete binds you, a relative works or has worked there, you'd agree to a
background check, and interviews may be recorded or texts sent. Press **🗂 My answers** at
the top of the board, or run `python -m pipeline.apply_form answers`, and answer them
once. Every form that asks then gets your answer, worded the way that form wants it.

- It answers only a question it is sure about. One it can't be sure of, such as a
  sponsorship question on a job in another country, is still yours, and the card says why.
- For the office, you say how far from home it may be and up to how many days a week. A
  form is told Yes only when its office is clearly within that distance, and everything else
  it says holds too. Any other office is still yours to answer. Distances are straight lines
  between the middles of two towns, so a drive is longer.
- For pay, tick **Say “Negotiable” instead** and a form gets your figure only when it asks
  for one. Some take only a number, so give one yearly amount for those too.
- Read what you signed before you say that no agreement binds you: an employer may rely on
  it. If one might limit where you work, choose that, and you are asked each time.
- Anything you leave empty is asked on each form, as before. Changing an answer on one
  application changes it there alone. Changing it in **My answers** holds back any
  application you had approved and that hasn't gone yet, so you can look at it again.
- **About you** is for the diversity questions: gender, race, veteran status, disability.
  They are optional, and left blank until you answer them there. They are never guessed
  and never shown to an AI.
- One box lets it accept an employer's privacy notice for you. It is off until you tick
  it, and a line that asks for anything more is still shown to you.

Your answers are in `output/applications/` on the computer that fills in the forms. The AI
is no longer asked to draft answers to these questions.

It sends nothing to an employer on your never-apply list (the list has to be in
`config/search.yml`, even if it is empty: `never_apply: []`), nothing when the posting or
the site's terms turn automation away, nothing twice, and at most 5 a day unless you set
another number. If the form has changed since you approved it, you see it again first. A
role counts as applied only once the employer's confirmation page appears.

**Have them filled in every day.** Put this in `config/search.yml`, and run
`python -m pipeline.packets` from a timer (see "A few ready each day" below):

```yaml
applications:
  prepare: true
  hidden_check: send      # most of these forms check for bots out of sight
```

The best roles whose form it knows are then filled in and wait for your yes, 5 at a time
or as many as you want kept ready (set above the **📋 Ready** list; a `per_day` in your
search settings counts instead). Each one gets a Discord message of its own, which says
whether it needs answers or only your yes and links to it on your board (at most 5 of
these a day; the day's own message counts the rest). You also get a message when one you
approved wasn't sent, or may not have been. A role whose form can't be filled in stays in the list to apply to by hand,
and a form that keeps failing is tried again only every few days. If a search config can't be
read, nothing is prepared that day and the message says so, since your never-apply list
is in there.

"Nothing twice" is kept in `output/applications/` on the computer that sent it, so send
from one place only. If a hosted board is to do it (see "A form filler for a hosted
board" below), run `python -m pipeline.apply_form stop` in every other copy. If one of
those has sent any already, mark them Applied on the board itself before you switch: a
Push from another copy reaches a board only with the next daily run on GitHub.

- **Bot checks.** It never hides what it is and never gets past a check. Most Greenhouse
  forms also check out of sight, and it leaves those to you unless you add
  `hidden_check: send` under `applications:` in `config/search.yml`. If the site then
  stops it, the role is yours to finish by hand.
- **A code by email.** Greenhouse may first email you a code, to know that a person is
  sending the application. The form is then held open for up to 10 minutes, and you
  enter the code on the card (or in the terminal), which sends the application you
  approved. The board says so when one is waiting, and with Discord set up you get a
  message too. Millhand never reads your email for the code, and never stores it.
  If you never entered one, **Try again** on the card starts it over, with a new code.
  It asks you first to make sure that no confirmation has come from the employer.
- **Self-identification.** Optional questions about gender, race, disability or veteran
  status are left blank, and it says so. To have them answered, press **Answer them
  instead** on the card, or run `python -m pipeline.apply_form self-id 123`, once. Those answers stay in
  `output/applications/` where your board runs, and no AI sees them.

### Auto: send the ones that need nothing from you

Off until you switch it on, with the **Auto: off** button at the top of the board. The
daily run above then gets ready the applications that need nothing from you, and the
board sends them without a tap. Everything else waits for your yes, as before.

One goes by itself only when all of this is so:

- Your profile, **My answers** or an answer you approved covers every question it has to
  answer. Optional questions they don't cover are left blank. A text you wrote on another
  employer's form doesn't count, as it may be about them. An answer of up to six words does.
- It uses your own résumé, with no letter. Nothing in it was written by an AI, apart from
  answers you have read and approved. (You can [change that](#let-auto-send-what-an-ai-wrote).)
- It doesn't ask you to agree to anything, apart from what you said yes to in
  **My answers**: a privacy notice, interviews being recorded, or texts.
- The role scores 4.5 or more, its evaluation says to apply, names nothing that may rule
  it out and doesn't find the posting suspicious, and it is clearly somewhere you can work.
- You didn't start it yourself, keep it back, or skip the same job elsewhere on the board,
  and it isn't one you approved that then didn't go.

You set the score, the most in a day (3) and in 7 days (10), the hours it may send in (9
to 21) and how long you get to look first (2 hours; 0 sends at once). The ones you sent
yourself count too, and a number above 5 lets you send that many yourself, whether or not
Auto is on. If your search settings have a `per_day`, no more than that go in a day,
whatever you set here.

With Discord set up, you get a message when that time starts and another once it was
sent. **Don't send this one**, on its card, keeps it back. An application whose card you
have just opened is left alone for 10 minutes.

It stops until the next day if an employer's emailed code isn't entered in time, or if
three in a row don't go. **⏸ Stop applications** stops it at once. What was ready before
you switched it off, or stopped it, waits for your yes when you switch it back on.

- It needs `hidden_check: send` (above) for most forms. It doesn't need `prepare: true`,
  but `prepare: false` keeps it from getting any ready.
- It sends only while the board is running, so it suits a board that is always on. Switch
  it on in one place only.
- Names you add under **Also never** count like your never-apply list, on that board.
- If you use other copies, set `PUSH_ON_REFRESH=true` where it runs, so they learn what
  was applied to.

#### Let Auto send what an AI wrote

**Also send what an AI wrote, without my reading it first** is a box on Auto's panel, off
until you tick it. Auto then also sends the résumé made for the role, the cover letter, and
drafted answers to the form's own questions.

They may use only what your profile says. A second request to your AI checks each of them
against it. A résumé that doesn't pass is replaced by your own. A letter or an answer is
left out, or waits for you if the form insists on it. **The check can still miss
something**, such as "led" where you helped, and it goes out in your name. In a test with
168 false claims it let 7 through on Claude Sonnet 5.5 and 3 on Claude Haiku 5.5, which
also turned down more of what was true.

- Questions about work permission, pay, where and when you can work, and who you are aren't
  for the AI. Those come from **My answers**, or wait for you, and the check turns down an
  answer to one that slips through. An answer that comes to a No waits for you too.
- It stays out where the posting or the form says it wants nothing written by AI.
- Everything you haven't read is marked on the card, before and after it goes.
- Untick the box and what is ready waits for you. Ticking it again doesn't send those.

### What happens at the Submit button — your call

By default **the agent does not submit anything.** It opens the posting, fills the
form, checks it against your profile, and then stops and marks the row
`ready-to-submit`. You open that row, read what it wrote, click Submit yourself,
and set the row to `applied`. Until you do, that role comes back at the **top** of
its board's work-order every time — under a heading that says *"Waiting for you:
form filled — open it, check it, click Submit"* — so a half-finished application
can't quietly disappear.

Set `HANDOFF_SUBMIT_POLICY` in `.env` (or on the wizard's Local settings step) to
change that:

| Policy | What the agent does |
|---|---|
| `stop-before-submit` *(default)* | Fills and reviews every application, stops before Submit, records `ready-to-submit`. You click Submit and record `applied`. |
| `submit-all` | Submits everything it prepares. |

The other statuses an agent writes back are `claimed` (in progress), `handoff`
(blocked on something only you can do — a login, a CAPTCHA, a verification code)
and `skip:<reason>`. Anything recorded is remembered across every board, so a role
you applied to on LinkedIn never resurfaces on Indeed — with two deliberate
exceptions: `ready-to-submit`, and a `claimed` row nothing else replaced, which is
forgotten after 12 hours (`HANDOFF_CLAIM_TTL_HOURS`) so the roles of a session
that crashed come back on their own.

The work-order goes by the statuses on your board, whether or not you have pushed
them: a role you marked Applied there isn't offered, and one you moved back to
Evaluated is, unless the agent has already recorded what it did with it. Of
several openings with one title at one employer, it offers one and the build's log
names the others: hand those off yourself, from their cards.

### Choosing an agent CLI

`BATCH_CLI` picks the agent CLI used for applying and for `--batch` evaluation.
Free options come first, and the default needs no API key at all:

| CLI | Tier | What that means | Install |
|---|---|---|---|
| `opencode` — OpenCode **(default)** | free | Its Zen gateway's rotating free hosted models need no key at all, but [some keep or train on what they are sent](https://opencode.ai/docs/console/models/), which is your CV and profile, and OpenCode picks one unless you do: [choose one first](#opencodes-free-models-and-your-data). Or bring a free AI Studio Gemini key (`gemini-3.1-flash-lite`, ~500 requests/day ≈ 6–12 prepared applications; Google may use those prompts too). A paid Anthropic or OpenAI key plugs into the same CLI, so this is also the upgrade path. | `curl -fsSL https://opencode.ai/install \| bash` (or `npm install -g opencode-ai`) |
| `agy` — Antigravity CLI | free | Google's successor to Gemini CLI for individuals. The free Individual tier has a **weekly** agent quota (small — reports of ~20 requests/day and multi-day cooldowns), so expect a few prepared applications a week, not a day. Google may use your prompts — which include your profile — to improve its products unless you opt out in Antigravity's privacy settings. **Apply only:** career-ops' batch runner can't run it at the version this copy pins, so `--batch` refuses it before the scrape. Name another CLI in the shell for that run (`BATCH_CLI=opencode ./run.sh --batch`, plus `AGENT_MODEL` if yours names a model for `agy`), which leaves `.env` — and the CLI that applies for you — as it is, or use `--evaluate-batch`. | `curl -fsSL https://antigravity.google/cli/install.sh \| bash` (Windows, in PowerShell: `irm https://antigravity.google/cli/install.ps1 \| iex`) |
| `gemini` — Gemini CLI | free | Google stopped serving **personal logins** on 2026-06-18; the CLI still runs on a `GEMINI_API_KEY` from AI Studio at the API's free-tier limits. The launcher starts it on `gemini-3.1-flash-lite` (~500 requests/day) because the CLI's own default Flash model gets ~20 a day on a free key. Free-tier prompts may be used to improve Google's products. | `npm install -g @google/gemini-cli`, then put a key from [aistudio.google.com](https://aistudio.google.com) in `.env` |
| `claude` — Claude Code | paid | A Claude Pro subscription or API credits; no free tier. The strongest at driving a browser through a long application form. | `npm install -g @anthropic-ai/claude-code` |
| `qwen` — Qwen Code | paid | The free login ended 2026-04-15, so it needs a paid API key now. | `npm install -g @qwen-code/qwen-code` |

`python -m pipeline.agent_cli --list` prints this table with what's installed
marked; `--check` tells you whether the one you configured is on your PATH and
how to install it if not. Set `AGENT_MODEL` to start any of them on a specific
model. Before the agent can drive a browser it needs the Playwright MCP server
registered. The easiest route is the Setup wizard: **Setup → Local settings →
Register browser bridge**, which does it for the CLI you picked. From a terminal
it is one command, whichever CLI you use — run it from the repo root, with the
venv's python, since `pipeline` is found by the working directory rather than
installed:

```bash
.venv/bin/python -m pipeline.agent_cli --register-mcp        # Windows (Git Bash): .venv/Scripts/python.exe -m ...
```

#### OpenCode's free models and your data

Applying and `--batch` send your CV and profile to the model. Some of OpenCode's
free models keep what they are sent or train on it, some ask not to be sent
personal data at all, and if you don't choose a model, OpenCode chooses one. So
choose before you run anything (the UI's career-skill commands send their prompt
as soon as OpenCode opens):

1. Find a free model that the Privacy section of
   [OpenCode's page](https://opencode.ai/docs/console/models/) doesn't list as an
   exception.
2. For applying, start `opencode`, type `/models` and choose that model. OpenCode
   remembers it for the sessions you open later, **🤝 Hand off** and career skills
   alike.
3. For `--batch`, name it: `AGENT_MODEL=opencode/<model> ./run.sh --batch`
   (`opencode models` prints the names). If that model is gone, the jobs fail
   rather than go to another one.

The list changes often, and when the model you chose with `/models` leaves it,
OpenCode goes back to choosing for you. So look at the model named under the
message box before you paste a Hand off prompt.

`AGENT_MODEL` can go in `.env` too, but it doesn't reach a session you start
yourself, and OpenCode 2 then refuses the career-skill commands
(`Unrecognized flag: --model`).

On 2026-12-25 that page said the providers of DeepSeek V4.1 Flash 1214 Free and
Hy4.1 flash Free keep nothing and don't train on it. OpenCode 1.19.6 and 2.6.7,
with no key and nothing chosen, opened on Big Pickle, which may be trained on
what it is sent.

### Applying by hand: the apply kit

To apply to a role yourself, open its report in the UI and choose **📋 Apply
kit**. It gathers the posting link, a résumé tailored to that role (a one-page
PDF built from your `PROFILE.md`, which needs LibreOffice), a cover letter to
copy or download as text, and your standing answers with a Copy button each.
Roles below the tailoring line (`APPLY_TAILOR_MIN_SCORE`, 4.0 by default) and
roles the evaluation said to skip get your own résumé, labelled "not tailored",
and no letter until you choose **Tailor anyway**; anything tailored uses your AI
key. When you've applied, **Mark Applied** sets the role's status; **Skip this
role** does the same for one you decide against, and **Undo** takes back a wrong
tap.

The kit opens with what helps you decide, taken from the role's evaluation: the
score and verdict, the pay, why it fits, and the biggest concern. Building it
also looks for the same opening on the employer's own site, with no AI call, and
puts that link first when it is certainly the same job. It warns you when the
employer's site says the job is closed, and when it looks like a contract role or a
recruiter's posting that doesn't name the employer. The board, the report and the kit
are laid out for a phone as well.

**The form's questions.** Where the employer uses Greenhouse, which publishes
its forms, the kit lists that form's own questions in order. Elsewhere your AI
suggests up to six the form is likely to ask. Your contact details are filled in
from your profile. The questions **🗂 My answers** covers are answered from there,
or left to you. The rest get a drafted answer marked **Not approved**, with the
line of your profile it rests on. **✓ Approve** keeps an answer, **✎
Edit** lets you write your own, and an approved answer is offered again when
another form asks the same question (one about that employer stays with that
role). Nothing is sent anywhere: you copy each answer into the form yourself.

- A draft is thrown away, with the reason, when it names a tool, an employer or a
  number that isn't in your profile. This catches invented facts, not every
  overstatement, so read each draft before you approve it.
- ID details, anything to sign or consent to, agreements with an employer, criminal
  record, citizenship, your current pay, whether they may contact you and other
  people's details are never drafted or stored. You answer those on the form, except
  the ones you answered once for every form in **🗂 My answers**.
- Self-identification is never drafted or shown to an AI, and is kept only if you
  save an answer to it yourself (**About you** in **🗂 My answers**).
- If the posting or the form asks applicants not to use AI, nothing is drafted
  and the kit quotes the sentence.

Approved answers are kept in `approved-answers.json`, beside your `PROFILE.md`.

**A few ready each day.** `python -m pipeline.packets` builds the kits of the best
few roles and sends one Discord message saying how many are ready, with a link to your
board's **📋 Ready** list. It keeps 5 ready unless you say otherwise: **Change**, above
that list, sets how many (or no limit), the lowest score, and how many at one employer
(2). Where nobody has set a number there, `PACKETS_LIMIT` is it. Opening a role from that list opens its kit, or its application if one is under way. The message holds a count and a link: no company,
role or score. Run it from a timer on the machine your board runs on, after the
board's own daily refresh. With `applications: prepare: true` it also fills in forms
([above](#have-a-form-filled-in-for-you-greenhouse)).

- It takes roles still marked Evaluated, above the tailoring line and within
  reach, best first, and a job posted twice only once. Closed postings and employers on your never-apply list are left out.
- A kit that is still current costs nothing, so a day on which you applied to
  none builds none. New ones use your AI key, as **Build kit** does. When your profile
  changes, every kit on the list is written again, which adds up with a high limit.
- One run works for about 2 hours at most. Each role is on the list as soon as it is
  ready, and the next run carries on with the rest.
- A recruiter's posting that doesn't name the employer is listed for you to decide
  on, and nothing is built for it once that is known.
- Set `PACKETS_DISCORD_WEBHOOK` and `PACKETS_BOARD_URL` where it runs (`--no-send`
  sends nothing). If it fills in forms, that has to be the board on that same computer:
  the applications are kept there, and can only be opened there. What each build did,
  names included, is in
  `career-ops/output/packets.log` on that machine only.

Tailored résumés and cover letters now live in one folder per posting,
`career-ops/output/kits/<id>/`, so two roles at the same company no longer
share, and overwrite, one file (two openings listed on one careers page get a
folder each, too). The older `career-ops/output/<Company> -
resume.pdf` and `<Company> - cover.md` files are left where they are and never
used again; a kit makes a fresh one when you ask for it, and the work-order's
`--handoff-tailor` writes into the same per-posting folders.

## Local triage UI

A local web app for reading and triaging evaluation results, instead of scrolling raw markdown reports. Runs on your machine (FastAPI on localhost), and what leaves it is what you ask for: the cloud buttons below talk to your GitHub copy, and evaluating a job (**+ Add job**) or running a skill through the API sends the job and your profile to your AI provider.

```bash
./run-ui.sh                          # serve on :8000, read ./career-ops
./run-ui.sh --data path/to/extracted-artifact   # read a downloaded GHA artifact instead
./run-ui.sh --port 8123              # another port
```

On Windows, run it in Git Bash like the other scripts. Its dependencies (fastapi, uvicorn, markdown — `requirements-ui.txt`) are installed by `setup.sh`, and `run-ui.sh` installs them into the venv itself if they are missing, so there is no separate `pip install` step.

Then open http://localhost:8000.

**Views:**
- **Table** — sortable, filterable list of every evaluated role (default sorted by score, high→low); click a row to read its rendered report in a side panel.
- **Board** — kanban by status (Evaluated / Applied / Responded / Interview / Offer / Rejected / Discarded / SKIP). Drag a role between columns to change its status; changes are held locally (marked with a left border) until you push.

Point it at either your local `career-ops/` directory (if you run the pipeline locally) or a GitHub Actions artifact you've downloaded and extracted (the artifact has the same `reports/` + `data/applications.md` layout, but carries only that run's reports — the tracker in it is complete).

**Cloud buttons** (require the [`gh` CLI](https://cli.github.com) installed + `gh auth login`):
- **↻ Refresh** — downloads the most recent *successful* `daily-pipeline` artifact via `gh run download` and **merges it into your local tracker** (offline-first): cloud wins for shared roles, and rows only this board has — from a local `Run local`, an Add-Job, or a second opening for a title the cloud has (when its row and the cloud's both carry a req id, the two differ, and they are not the same job posting) — are preserved. So is the card you added for a job that was posted again, while the cloud's card for it is one the liveness re-check closed; if the cloud's card is still open, only one is kept, the cloud's, and Refresh (or Push) says which job it was. Each artifact carries that run's new reports, so local `career-ops/` accumulates the history as you refresh. On a fresh machine, a board attached to a copy that has been running a while, or after a gap longer than the 7-day artifact retention, the tracker rows still arrive in full but the report files behind them don't — run the **Export Reports** workflow once (Actions tab). The next Refresh applies the newest export by itself: it copies in only the reports the cloud's rows link that this install is missing — never over a file it already has, and never the export's tracker (the board's tracker comes only from the daily, through Refresh's merge) — and says how many it added. Each export is applied once, and only while its 7-day artifact lasts; Refresh never starts one, since that spends your Actions minutes. Until then, the report pane says the role's report hasn't reached this board yet. The merged tracker lives durably in `career-ops/`, so it survives restarts and is still there when you're offline or out of CI/CD credits. If GitHub is unreachable, your last-synced local data is left untouched.
- **▶ Run now** — starts a `daily-pipeline` run on GitHub (`gh workflow run`), the same search the daily runs. Before anything starts it asks GitHub what is running and says when your last run finished and roughly how many of your account's 2,000 free Actions minutes it took; it refuses, saying what is in the way and since when, while the daily, a Push's **Edit Tracker** or a **Seed Reports** run is queued or running: GitHub would cancel one already waiting, and behind one that is running a second search would only wait, run straight after it and spend the minutes again. It executes on GitHub; click Refresh once it finishes.
- **⇧ Push N changes** — appears once you've made status edits on the board. Pushes them to the cloud tracker via the `edit-tracker` workflow. It first refreshes the latest tracker and applies your changes on top, so roles the pipeline added since your last refresh aren't clobbered. A change to a role only this board has (added here, from a local run, or a second opening for a title the cloud has) is saved on this board instead, since the cloud tracker has no row for it; until the board has pulled the cloud tracker once (a Refresh after the daily has run), Push sends nothing and keeps your changes. Push and Refresh are refused — try again shortly; the message says what is running — while another Push or Refresh, a local run, a liveness re-check, a work-order build or an Add-Job evaluation is writing the tracker, and a local run, a work-order build or an Add-Job asked for during a Push or Refresh is refused in turn, since each rewrites the same tracker. `edit-tracker` shares a concurrency group with the daily pipeline, so a Push during a run **queues** behind it instead of racing it — but GitHub keeps only one queued run per group and cancels it for the next, so Push refuses, and keeps your changes, while a run of the group is already waiting to start; press it again once that run has started. A Push sent while a run is going waits behind it for as long as that run lasts (up to a couple of hours for the daily), and Push says so: a run started from outside the board before then — the scheduled daily, or one from the Actions tab — cancels it. The board goes on showing those statuses either way, so if a queued **Edit Tracker** run shows up cancelled in the Actions tab, re-drag those cards and Push again. Each change is sent with its company and role, and the cloud leaves out one whose number is another role in its tracker by then; your next Refresh puts it back among the waiting changes. **To send without pressing Push**, set `PUSH_ON_REFRESH=true` where the board runs (`.env`; on a hosted board, its service's environment): each Refresh, a timer's included, then sends what is waiting. It sends only while nothing of the group is running on GitHub, so nothing cancels it, and otherwise says so and tries again at the next Refresh. Each send is one `edit-tracker` run, about 2 Actions minutes.
- **⚙ Setup** — opens the guided onboarding wizard (see below).
- **⬆ Update available** — appears when the maintainer's template has changes that your copy on GitHub, or the folder this UI runs from, doesn't have yet (the weekly update reaches only GitHub). Clicking brings the folder level with your copy, merges the template's latest `main` and pushes, which updates the local UI and the cloud copy in one step (restart `run-ui` afterward to load the new code). If something is in the way, such as a merge conflict or a file you changed, it leaves your folder as it was and says what to run. Cloud-only users can instead run the **Update from Template** workflow from the Actions tab, which needs a token when an update [changes a workflow file](#pulling-updates-from-the-template-later). Neither one touches `career-ops/`, which is a separate clone — if yours was cloned from the maintainer's fork, it keeps tracking the fork until you re-point it, and re-running `./setup.sh` prints the commands.

`gh` targets the repo of the directory you launch from; set `JOB_SEARCH_REPO=owner/name` to override.

### Triaging from your phone (LAN mode)

The UI binds `127.0.0.1` and refuses cross-origin POSTs, so only this machine can
reach it and it needs no password. To read the board from a phone on the same
network:

```bash
UI_PASSWORD='a long passphrase' ./run-ui.sh --lan     # Windows: the same, in Git Bash
```

- **`UI_PASSWORD` is required.** LAN mode puts the UI on every interface of this
  machine, so both the launcher and the server refuse to start without one (each
  checks it, because the launcher can't read `.env` and the server can). Any
  username works; the password is what's checked, on every request.
- Basic auth over plain HTTP is for a network you trust. **Stop the server before
  joining another one.**
- From the LAN the UI can move a card between columns, push that to the cloud, and
  refresh from the cloud — and nothing else. Reset, Update, running the pipeline,
  the Setup wizard, launching an agent and building a hand-off stay loopback-only:
  they run programs and rewrite config, which isn't what a phone is for. So do
  the few reads behind those controls — a role's hand-off prompt, the Setup
  wizard's saved answers and its checks, the template-update check — since
  hiding a button doesn't stop someone fetching its address.
- **Behind a reverse proxy, pass the real client address through.** The proxy is
  the TCP peer, so without it every request looks local and those loopback-only
  routes open to anyone with the password. nginx: `recommendedProxySettings` (or
  `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`) plus uvicorn's
  `--forwarded-allow-ips 127.0.0.1`. A proxy that sends only `X-Real-IP` does not
  count — uvicorn does not read it — so the server treats any forwarded header on
  a loopback peer as remote and refuses rather than silently opening.
- `UI_ALLOWED_HOSTS` is the comma-separated list of names/addresses a browser may
  use in the URL bar. Left unset the server works them out at startup and prints
  what it accepted; set it when that guess is wrong.

#### Hosting the board for other people

A household can run the UI on a home server for people with no terminal: one
server process (a "board") per person, each from its own checkout, behind a
reverse proxy that signs each person in (oauth2-proxy with GitHub, say) and
sends that person's board its password. That is not `run-ui.sh --lan`, which
trusts a connection from the machine itself as you sitting at it, while behind a
proxy on the same machine every connection comes from it. Give each board's
service:

- `UI_LAN=1`, `UI_PASSWORD` (the proxy puts it in the `Authorization` header in
  place of whatever the browser sent) and `UI_ALLOWED_HOSTS` (the site's name).
- uvicorn's `--forwarded-allow-ips 127.0.0.1`, with the proxy forwarding the
  real client address as above.
- **Never `UI_TRUST_LOOPBACK_PEER`**, the switch `--lan` sets for that local
  trust: behind the proxy it would make anyone who can sign in the admin.

That alone is the LAN view: move cards, Push, Refresh. **Owner mode** lets the
board's owner do more from the page:

- The service sets `UI_REMOTE_OWNER` to the owner's GitHub login. Never in
  `.env`: the server ignores this name there.
- The proxy sets `X-Millhand-Login` to the signed-in login, replacing any value
  the browser sent. A request with the password and exactly one such header
  naming the owner is the owner's. Any other request keeps the LAN view: one
  with no header (a scheduled refresh, say), or with another login, which is
  refused the owner's routes rather than handed them.
- The server refuses to start with `UI_REMOTE_OWNER` unless `UI_LAN` is set,
  alongside `UI_TRUST_LOOPBACK_PEER`, or when it isn't a GitHub login.

In this version owner mode unlocks six things. The first is **+ Add job**,
evaluating a job by its link. The server opens a link only at a public address on port 80 or 443,
and re-checks every redirect, so a link can't be used to read the household's
own services. On IPv6 a home network's addresses are public ones, so the server
also refuses its own IPv6 networks, and any network listed in
`MILLHAND_FETCH_DENY` on the board's service (addresses or CIDRs separated by
commas or spaces): list the ISP's delegated IPv6 prefix and the household's
public IPv4 address there. A malformed list makes the board refuse every link
until it is fixed. Where the delegated prefix can't be listed, take IPv6 away
from the board's service instead, since a LAN device outside every network the
server knows of stays reachable. A page is given 45 seconds and 5 MB, so a slow
or huge one can't hold the board. When it can't read the page it says so and
evaluates nothing, and the person can paste the job description into the form
instead (on a server without the `requests` package the form asks for it up
front); a paste has to be the description itself, not the link again. Before
anything is spent it checks the AI provider's key and software, the person's
profile on the board, that career-ops can merge the result, and that the job
isn't already on the board. Refresh and Push are refused while an evaluation runs.

The second is **⚙ Setup**, so a person can set up their copy from the board
without a laptop: upload a résumé, answer the steps, add an AI key and the
daily digest, and Save. The Local settings step and the Danger zone aren't
shown on a board. The server refuses what in them is its own (the agent CLI it
would start, its handoff folder and submit policy, Ollama, a reset of its
files), and the board's AI provider and key are set on the Provider step;
choosing a separate tailoring model isn't offered on a board yet. A Save
writes the setup on the board and sends it to the person's copy on GitHub as
secrets and variables, using the board's GitHub token, so that token needs
**Secrets** and **Variables** read and write on the copy as well. A token
without them is named when the wizard opens, and a Save that can't even list
the copy's secrets stops before it writes anything; one that can read them but
not write them is found out only at the end, when the Save says what it saved
on the board and what GitHub refused. A Save that would replace a setup the copy
already has on GitHub with one the board lacks (a copy set up on a laptop and
never seeded, say) stops until the person chooses **Replace what's saved on
GitHub**.

An AI key typed in Setup is always saved as the copy's own secret, for its
daily cloud run. On the board itself, a key the admin set for that provider in
the service's environment stays in charge, and the page says so: the person's
key waits in the board's `.env` and takes over only if the admin's is removed.
On an owner board, `.env` may set only AI keys and model choices (the provider
keys, `BATCH_PROVIDER`, `BATCH_MODEL`, `TAILOR_PROVIDER`, `TAILOR_MODEL`,
`COVER_MODEL`, `GEMINI_FREE_TIER` and `ANTHROPIC_EFFORT`). The server ignores
every other name there and logs which ones, and `hosted check` reads `.env` the
same way.

The third is **▶ Run now**, which starts the person's daily search on GitHub
when they want it rather than at the scheduled hour. It spends their account's
Actions minutes, not the server's, and nothing caps it: before it starts, the
page says when the last run finished and roughly how many of the account's
2,000 free monthly minutes it took. It refuses while the copy's daily, an Edit
Tracker or a Seed Reports run is queued or running, and says what is in the way
and since when: GitHub would cancel one already waiting, and behind one that is
running a second search would only wait, run straight after it and spend the
minutes again. Starting a run takes
the board's token **Actions** read and write on the copy, which Push already
needs; a token without it is named in the refusal. The page doesn't watch the
run: its new roles arrive with the board's next Refresh.

The fourth is **🩺 Re-check liveness**, which checks the postings of the
person's evaluated roles and marks the closed ones Discarded, for Push to send
to their copy. Every request goes to LinkedIn's public job endpoint or Indeed's
API, never to an address taken from the tracker, so it needs none of Add-Job's
link checks. Indeed's check needs `python-jobspy`, which a board never has (it
never scrapes), so a board leaves Indeed roles to the daily run, which checks
them on GitHub, and says how many it left; `hosted check` says so too, as a
limit rather than a fault. A role the person has given a status that hasn't
reached the tracker yet is never Discarded over, and a re-check runs beside an
evaluation rather than refusing it. Pressed during the hourly Refresh, it is
refused at once rather than left waiting.

The fifth is the **📋 Apply kit** in a role's report, for applying to it by hand:
the posting link, a résumé tailored to the role as a PDF, a cover letter to copy
or download, answers to the form's questions for the person to approve, and their
standing answers (work authorization, pay, location) each with a Copy button,
then a reminder that self-identification questions are theirs to answer on the
form. A role that scored below the
tailoring line, or one its evaluation said to skip, gets the person's own
résumé, labelled "not tailored", and no letter, until they choose **Tailor
anyway**. Tailoring uses the board's AI key, and the page asks first before a
rebuild or Tailor anyway. When a part couldn't be made, or has gone out of date,
the kit offers one button that builds just that part and keeps the rest. A board
without LibreOffice still builds the rest of the kit and says, in words, that
the résumé couldn't be tailored and to ask whoever runs the server (`hosted
check` names what to install, and its `--strict` fails until it is); once it is
installed, that note goes and the kit offers to build the résumé. A board with
no AI key still opens a kit already built, and still builds one for a role below
the line, since that uses no key; only the buttons that would use one are off,
with the reason. The page shows the build's steps as they happen, and a build
keeps going if the page is closed, so reopening the kit picks it up again. Once
the application is sent, **Mark Applied** is the same status change as dragging
the card, and Push sends it to the cloud tracker. **Skip this role** beside it
works the same way. The server can't ask Indeed for a posting's description or its
link to the employer (it has no scraper), so the cloud's daily run looks both up for
the best open roles and the next Refresh brings them. A kit built before that says so
and offers to be brought up to date. For an Indeed role the daily run didn't cover,
the server searches the employer's job list instead.

The sixth is **🎤 Interview prep** in a role's report: interview notes written on
the board, with its AI key, from the role's evaluation, the person's profile and
whatever they paste about the interview, with no web research, and a list of
searches to do themselves (see **Interview prep without an agent**, below).

A board runs one AI task at a time (an evaluation, a Setup save, an apply kit or
interview prep) and refuses a second with a sentence. Each of those tasks logs a line for each
AI caller it paid, counting the requests it sent, such as
`[spend] mode=owner feature=add_job provider=gemini model=… calls=1` — an apply
kit can log two, one for the résumé and one for the letter and answers, which may use
different providers or models — so whoever runs the server can see what was
spent on whose key. Each refusal or failure is explained in a plain sentence,
and the ones only the server's admin can fix say "Ask whoever runs this
server". Everything else stays refused, and the page hides its buttons.

`packages.<system>.board` in [flake.nix](flake.nix) is that board: the UI plus
[`requirements-board.txt`](requirements-board.txt) (the provider SDKs,
`requests`, the résumé readers and writer), `gh`, `git`, Node.js, LibreOffice
and fonts metric-compatible with Arial and Calibri, plus `millhand-hosted`,
which is `python -m pipeline.hosted`, run from inside a board's checkout. Its
`pack` and `seed` are how a setup made on a laptop reaches its board, since a
board's checkout has none of it and the GitHub secrets can't be read back (the
other way is to set it up again in ⚙ Setup on the board).
`packages.<system>.ui` stays the lighter, triage-only package.

```bash
nix run .#board -- --host 127.0.0.1 --port 8801 --forwarded-allow-ips 127.0.0.1   # the server: uvicorn's own flags
python -m pipeline.hosted provision   # career-ops at the career-ops.ref pin, plus the npm packages; repeats only what changed
python -m pipeline.hosted check       # which AI features this board can offer, why not, and who fixes it (--json; --strict fails only on what the admin must fix)
python -m pipeline.hosted pack > seed.tgz   # on your laptop: the setup files, never .env or search.local.yml
python -m pipeline.hosted seed < seed.tgz   # on the board: writes only those files; --replace to overwrite
```

`pack` keeps your self-identification answers (gender, race or ethnicity,
veteran and disability status) out of two of the files it packs: it removes them
from `profile.yml` first, as every pipeline run does, and packs nothing if it
can't, and the Setup wizard's saved answers travel without them. Your
`PROFILE.md` travels as it is, because it is yours, and an older one can still
hold those answers under Standing answers: setup wrote any you had given it
there until mid-September 2026, and until late November 2026 the browser agent
was told to add them. Delete those lines by hand before you pack, since nothing
on the board would ever remove them.

**A form filler for a hosted board.** A board's own process holds its keys and can reach
your home network, so it never starts a browser itself. `packages.<system>.form-filler`
is the form filler alone (`millhand-form-filler`). Run it as a user of its own, with no
keys and no way into the home network, started by systemd on a unix socket with one
process to each connection (`Accept=yes`, `StandardInput=socket`,
`StandardOutput=socket`, and `StandardError=journal`, or its errors go into the socket
too). Then set `FORM_RUNNER_SOCKET` to that socket in the board's environment. A board
ignores the name in its `.env`. `hosted check` says whether it answers and what the
person's settings leave to them.

The person's settings have to be on the board too: `filter: never_apply`, and under
`applications:` `hidden_check` and `prepare` if they want those. To send only that file,
which replaces the board's saved searches as well:

```bash
tar -czf seed.tgz config/search.yml                  # in their own copy
python -m pipeline.hosted seed --replace < seed.tgz   # on the board
```

### Running career-ops skills from the UI

After the cloud pipeline has scraped and scored, open a role's report in the side panel — each report has a row of **skill actions** that run the matching career-ops mode for that role:

| Action | What it does | Runs via |
|--------|--------------|----------|
| **Tailor résumé (Markdown)** | JD-matched résumé as `.md` you can drop into your own format | API **or** CLI |
| **Tailor résumé (PDF)** | ATS-optimized PDF (rendered with Playwright) | CLI only |
| **Interview prep** | interview notes for the role; the CLI's agent also researches the company live | API (no web research) **or** CLI (with web research) |
| **Apply assistant** | reads the application form in your browser and drafts answers | CLI only |

Each skill runs one of two ways, and you choose per action:

- **API** — a bounded provider call (uses the LLM keys you already configured). Zero install, finishes in place, returns a downloadable file. No live web research or back-and-forth — so only the résumé-markdown skill offers it among these actions, and interview prep has a button of its own (below).
- **CLI** — hands you a ready-to-run command for your agent (`BATCH_CLI`, default `opencode` — see [Choosing an agent CLI](#choosing-an-agent-cli)). Interactive, can pull the live JD, search the web, and drive a browser. The result panel shows the command with **Copy command** and **▶ Run in terminal**, which opens a new console window with the command pre-loaded (Windows → `cmd`, macOS → `Terminal.app`, Linux → the first emulator on PATH from a known list, or whatever `$TERMINAL` names). The agent always runs in *your* terminal, where its tools and cost are visible — we never run it inside the UI process. Every skill supports this path.

The UI shows whichever paths each skill can use (an agent CLI on your PATH, an API key, or both). Set **`SKILL_PATH_DEFAULT=api|cli`** in `.env` to skip the chooser; leave it `ask` (default) to pick each time — handy if you'd rather spend an agent-CLI membership than API credits, or use the API for batch scoring and the CLI for tailoring.

**Which should I use?**
- *API* — fast, no install, good for tailoring résumés at volume; pick this if you don't want to install an agent. (Résumé-markdown, and interview prep without web research.)
- *CLI* — interactive, with live web research and a real browser. Required for **PDF**, **interview-prep** with company research, and the live **apply** assistant (they need tools the API path can't provide), and best when you want to iterate or pull the freshest JD.
- *Both* — API for quick tailoring, CLI for depth and the browser-driven skills. Recommended for an active search.

**Interview prep without an agent.** The **🎤 Interview prep** button beside **📋 Apply kit** writes the role's prep on the server, with your AI key, in a minute or two: a box first asks for anything you know about the interview (the invite, who you're meeting, the format; up to 4,000 characters, optional). Those notes are sent to your AI provider with the request, so leave out meeting links, passcodes and phone numbers; a link found only in them is never copied into the prep, which says it left one out. It works from the role's evaluation report, your profile and the job description an apply kit saved, and looks nothing up: it says so in a banner at the top, asks the AI to tag every likely question `[inferred from JD]`, and ends with **Research to do yourself**, a list of searches (interview reviews, pay, the people, the news) built from the company and role. It is saved where career-ops' own mode saves it, `career-ops/interview-prep/<company>-<role>.md`, so your agent and career-ops see the same file (two openings with the same title at one company therefore share it, and the page says when the prep there was written for the other one), and it is shown in the report pane with a Download link. **Prepare again** replaces it (your notes aren't kept, so paste them again); a prep your agent wrote there, with web research, is shown and never replaced. Locally the launchpad's **Interview prep (agent + web research)** is still the CLI one.

**One-time setup for the browser-driven skills** (Apply assistant + PDF résumé). `setup.sh` does both of these for you now; the steps below are the manual fallback if setup couldn't (no agent CLI on PATH yet, install failure, etc.) — the UI also surfaces them inline when you run the affected skill, and the Setup wizard has a **Register browser bridge** button beside the CLI picker.

- **Apply assistant** drives a live browser; your agent needs the **Playwright MCP server** registered. Each CLI registers it differently — some take a command, some want an entry merged into a config file — so one command covers whichever you use:
  ```bash
  # From the repo root, with the venv's python (Windows, in Git Bash: .venv/Scripts/python.exe).
  .venv/bin/python -m pipeline.agent_cli --register-mcp                # the CLI you configured
  .venv/bin/python -m pipeline.agent_cli --register-mcp opencode       # a specific one
  .venv/bin/python -m pipeline.agent_cli --register-mcp-all-installed  # what setup runs
  ```
  It is safe to run before the CLI is installed — you get the install line instead of an error — and safe to run twice. Without it the agent says it "doesn't have Playwright in this session" and falls back to asking you for a screenshot.
- **PDF résumé** (and the Apply assistant the first time it drives the browser) need **Chromium installed locally**, from inside the career-ops clone:
  ```bash
  cd career-ops
  npx playwright install chromium
  ```
  (~150 MB. Idempotent — re-running setup is cheap.)

> Security: the UI is localhost-only and now refuses cross-origin state-changing requests, so a web page you have open can't trigger skill runs, cloud actions, or secret writes behind your back.

### Guided onboarding (`/onboard`)

Instead of running the CLI setup + `base64` + `gh secret set` by hand, the
**⚙ Setup** wizard does it from the browser. Walk through a short form — upload
your resume (Markdown, DOCX, ODT, or PDF — a Markdown resume also gets a PDF
rendered for application uploads, which needs LibreOffice) and, optionally, your
résumé-tailoring guidance (typed, or imported from a document), enter target roles /
compensation / locations / boards, pick an LLM provider and paste its API key,
say where the [daily digest](#the-daily-digest) should be delivered, and pick
your [agent CLI](#choosing-an-agent-cli) and [submit policy](#applying-to-jobs) —
and on submit the server:

1. extracts your resume text (`pipeline/resume_text.py` dispatches by format:
   pdfplumber for PDF, python-docx for DOCX, odfpy for ODT),
2. generates `profile.yml`, `cv.md`, `_profile.md`, and `search.yml` via
   `setup-profile.mjs --from-json` (same generators as the CLI — one source of truth),
3. base64-encodes them and writes all required **GitHub secrets** (`gh secret set`,
   value piped via stdin so keys never hit argv/logs), plus your provider key, the
   digest's delivery secrets, and the repository variables the daily reads —
   `BATCH_PROVIDER` / `BATCH_MODEL`, the digest's thresholds, your Gemini free-tier
   limits, and whether to merge template updates weekly.

Re-opening it later prefills from the files a run actually uses, so it doubles as
an editor: change one answer and Save. A blank secret field means "keep the one I
already saved", never "unset it".

If your `PROFILE.md` grows past about 33 KB, it no longer fits in a GitHub secret. Save
then removes the older copy from GitHub and tells you, and your daily run scores jobs
from your CV and profile settings until you shorten the file and Save again.

**Left "Roles to avoid" blank in an older version? Check it.** Setup kept the
example's exclusions, so jobs with "senior" or "manager" in the title were dropped
without a word. The terminal questions used "junior", "intern" and "manager" instead.
Open **⚙ Setup**, clear the box on the Roles step and Save, which updates your GitHub
copy too. Without the page, empty `negative_titles` in `config/search.yml` and replace
the `SEARCH_CONFIG_B64` secret if you added it.

**Set up with a Word, PDF or ODT résumé in an older version? Check your CV.** It
could leave out your jobs, certifications or volunteer work, and every evaluation,
letter and résumé is written from it. Open `career-ops/cv.md`. If something is
missing, open **⚙ Setup**, upload your résumé again and Save: that rebuilds the CV
and updates your GitHub copy. If you set up in the terminal, run
`node setup-profile.mjs` and then `./setup.sh` again, and replace the `CV_MD_B64` and
`PROFILE_MASTER_B64` secrets if you added them. `PROFILE.md` in your handoff folder
follows, unless you or your agent changed it: then add what is missing under its
"Role fact bank" yourself. Roles already scored keep their old scores. Setup now says
so when it finds no work experience heading in a résumé.

It **refuses to write to a public repo** (same privacy guard as the workflows),
and the status line up top shows the target repo, its visibility, and whether
it's already configured. After onboarding, click **▶ Run now** to kick off your
first cloud run, or let the next daily run pick it up by itself.

It needs the [GitHub CLI](https://cli.github.com), signed in with `gh auth login`:
it checks the repo's visibility before it writes anything, so without `gh` Submit
fails and nothing is generated, not even the local profile. For a local-only
setup, `node setup-profile.mjs` writes the same profile with no `gh` at all.

## The daily digest

Nobody wants to open the Actions tab every morning to find out whether anything
happened. After every cloud run — success or failure — the pipeline sends one
message naming the roles worth your attention: score, the evaluator's verdict
(`Apply` / `Consider` / `Research first`), the one line of reasoning, a link
straight to the posting, and the full reports attached as a single file. If the
run failed you get one line saying so, with a link to the run — and when it failed
because every evaluation did (an expired API key, say), the error itself. If nothing
scored high enough you get a one-line heartbeat, so silence always means something is
broken rather than "a quiet day".

**Discord, in about two minutes** (no account beyond the server you already have):

1. In your Discord server: **Server Settings → Integrations → Webhooks → New
   Webhook**.
2. Pick the channel it should post to, then **Copy Webhook URL**.
3. Paste it into the Setup wizard's **Daily digest** block (Provider step), or add
   it by hand as the repository secret `DIGEST_DISCORD_WEBHOOK` under **Settings →
   Secrets and variables → Actions**.

**Email instead, or as well:** set `DIGEST_EMAIL_TO` plus `DIGEST_SMTP_HOST`,
`DIGEST_SMTP_PORT` (587, STARTTLS), `DIGEST_SMTP_USER` and `DIGEST_SMTP_PASS`.
Gmail needs an [App Password](https://support.google.com/accounts/answer/185833)
with 2-step verification on — your normal password will not work. `From` defaults
to the SMTP user.

Either channel alone is enough, and an unset one is skipped. Tuning lives in
repository **variables** (same page, Variables tab) and each has a working
default: `DIGEST_MIN_SCORE` (4.0), `DIGEST_LIMIT` (10 roles), `DIGEST_ALWAYS`
(send the heartbeat), `DIGEST_ATTACH_REPORTS`, `DIGEST_NEXT_STEP` (replace the
closing "open the UI, Refresh, Hand off" line). `DIGEST_FAILURES_ONLY` (`true`)
keeps only the notice that a run failed, with no role named in it: for when the
daily applications message above is the one you want. The digest can never fail a run —
it exits 0 whatever happens.

To see what it would send, without sending anything: the digest reports what is
*new since a manifest*, so take the snapshot before the run and build the digest
after it, and blank the two channel variables for that one command — which
guarantees nothing leaves the machine, whether or not roles qualify.

```bash
# before the run — record which report files already exist
python -m pipeline.run_artifact snapshot --root career-ops \
  --manifest /tmp/manifest.json --delta reports
# after it — write the digest to a file instead of delivering it
DIGEST_DISCORD_WEBHOOK= DIGEST_EMAIL_TO= \
  python -m pipeline.daily_digest --root career-ops \
  --manifest /tmp/manifest.json --dump /tmp/digest.json
```

`--manifest` is required (it is what "new this run" is measured against), and
`__main__` loads `.env`, so a webhook configured there *is* used unless you blank
it as above.

## Running it for free

The default configuration costs nothing: GitHub Actions' free minutes, Gemini's
free API tier for evaluation, a Discord webhook for delivery, and a free agent CLI
for applying. Each of those has a ceiling, and the ones that bite are these:

- **Evaluation capacity** is about **500 evaluations a day** on
  `gemini-3.5-flash-lite`, the model ⚙ Setup gives your daily run when you leave
  the Gemini model blank. That is more than twice what a daily scrape usually
  produces, so it is not the constraint.
- **Actions minutes are.** The Free plan gives **2,000 Linux minutes a month per
  account**, shared by every private copy under it, and what makes a run long is
  pacing to Gemini's free tier — so a copy's cost is its model's pace times its
  volume. `gemini-3.5-flash-lite` is paced by its 15 requests a minute: two copies
  measured over a month at 64–110 evaluations a run took about 10 minutes a run
  on average (7–8 at the median), about **345 billed minutes a month each** once
  GitHub's per-job rounding and the maintenance workflows are counted — both
  together about a third of the budget. Count minutes, not copies.
- **`gemma-4-26b-a4b-it` gets through more in a day, but slowly.** Its
  tokens-per-minute budget binds first (an evaluation is a whole job description
  plus your profile): roughly 2,400 evaluations a day, at about 1.7 a minute. A
  run suggests it when more than 500 jobs are waiting. Use it for a big queue on
  your own machine, not for the daily: there 160–190 evaluations take **95–115
  minutes**, around 3,000 a month, which doesn't fit the budget even alone, and
  GitHub stops the job at 150 minutes, losing that run's evaluations.
- **A copy keeps the model it saved**, and a blank model used to mean Gemma. If
  your digest projects too many minutes, look at `BATCH_MODEL` under Settings →
  Secrets and variables → Actions → **Variables**: if it names a Gemma model,
  change it to `gemini-3.5-flash-lite`.
- **For shorter runs, use your own numbers.** The built-in rate-limit table is a
  hand-copied snapshot of the free tier and is only the fallback. Put your
  project's real limits from [aistudio.google.com/rate-limit](https://aistudio.google.com/rate-limit)
  into the Setup wizard's RPM/TPM/RPD boxes — they're usually more generous than
  the snapshot, and a looser per-minute limit is a shorter run at the same quota.
  Failing that, shrink the run: fewer search passes, a smaller `results_wanted`, a
  higher `min_score`. `python -m pipeline.gemini_limits --show` prints what's in
  effect and which limit is binding.
- **The digest does the arithmetic for one copy**, quoting each run's minutes and
  the monthly projection at that pace, and warning inside the last 10%. It can't
  see the account's other copies, so with more than one, add their projections
  together — and leave a little room for the maintenance workflows, which the
  projection leaves out (12–15 minutes a month per copy in that measurement).

**What paying buys**, in the order it's worth buying: a paid evaluation key removes
the pacing, and with it most of the minutes problem; paid Actions minutes (or a
Team plan) remove the budget; a paid agent CLI is better at driving a browser
through a long application form. None of the three is needed for the loop to run
end to end.

## Requirements

- **On Windows: [Git for Windows](https://git-scm.com/download/win)**, which installs Git Bash. Every script here is a bash script, and Windows runs the same ones macOS and Linux do, in Git Bash — there are no PowerShell scripts, so no execution-policy step. (WSL works too, being Linux, but isn't required.)
- Python 3.12 (jobspy pins `numpy==1.26.3`, which has no Python 3.13 wheel). `setup.sh` picks 3.12 itself: `python3.12` where it is on PATH, else on Windows the `py -3.12` launcher that the [python.org](https://www.python.org/downloads/) installer adds — so on Windows install it from there.
- Node.js 22.19+ (career-ops and profile setup; career-ops asks for 22.19)
- An agent CLI, for applying and for `--batch` — see [Choosing an agent CLI](#choosing-an-agent-cli). The default is free and needs no API key, but [choose its model first](#opencodes-free-models-and-your-data): some of the free ones keep or train on your CV.
- *Optional:* LibreOffice, to render PDFs — `--handoff-tailor`'s per-job résumés, and the upload PDF for a Markdown résumé. On Windows its installer leaves it off PATH; setup and the pipeline look under `C:\Program Files` for it too (or set `SOFFICE_PATH`).

## License

AGPL-3.0-or-later. See [LICENSE](LICENSE) for the full text.

You can use, change and share Millhand. If you change it and let other people use your version, including as a website, you must offer them its source code under the same license. Both pages of the web UI have a **Source code** link beside the title for this. It points here, so if you host a changed version for others, point it to your own source.

Earlier versions were released under GPL-3.0-or-later and stay available under it. So does code that other people contributed before the change.

Town names and coordinates in `pipeline/places.tsv.gz` come from [GeoNames](https://www.geonames.org), under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

Copyright (C) 2026 FrameAutomata

This program is free software: you can redistribute it and/or modify it under the terms of the GNU Affero General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version. This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

Note: this repository contains only the orchestrator. [JobSpy](https://github.com/speedyapply/JobSpy) (MIT) and [career-ops](https://github.com/career-ops-hq/career-ops) (MIT) are fetched at setup time as separate works under their own licenses.
