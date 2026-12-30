# Quick Start — Millhand

> **Privacy note:** if you plan to run this in the cloud via GitHub Actions, see the [Using this template](README.md#using-this-template) section in the README first. The short version: clone this template into your own **private** repo before enabling Actions. Local execution has no such concern — nothing about your search goes to GitHub. Either way, each evaluation (and each tailored résumé or cover letter) sends your profile and résumé text to the AI provider you choose, which on a free tier may keep it; a model you run yourself (a local Ollama, or your own endpoint) keeps it on your machine.

---

## What this does

Scrapes job boards, filters results against your resume, optionally pre-screens for liveness + dedup + LinkedIn description backfill, then feeds surviving jobs into [career-ops](https://github.com/career-ops-hq/career-ops) for AI-powered evaluation. Everything after setup is a single command.

---

## Prerequisites

- Python 3.12 (jobspy pins `numpy==1.26.3`, no 3.13 wheel). On Windows, install it from [python.org](https://www.python.org/downloads/windows/): setup finds it through the `py` launcher that installer adds
- Node.js 22.19+ (career-ops + profile setup; career-ops asks for 22.19)
- **On Windows:** [Git for Windows](https://git-scm.com/download/win), for **Git Bash** — every script here is a bash script, and Git Bash is where Windows runs them (see [Step 1](#step-1--install))
- A resume — Markdown (`.md`), DOCX, ODT, or PDF (the first three extract more cleanly than a PDF; a Markdown resume becomes your career-ops CV as written, and the wizard renders a PDF of it for application uploads, which needs LibreOffice)
- At least one of:
  - An agent CLI — for applying (see [Applying to jobs](#applying-to-jobs)) and for `--batch` interactive evaluation. The default, OpenCode, is free and needs no API key, but [choose its model first](README.md#opencodes-free-models-and-your-data): some of the free ones keep or train on your CV. See [Choosing an agent CLI](#choosing-an-agent-cli) for the full list with tiers and install lines. Any of them can be backed by a local [Ollama](https://ollama.com) model via `OLLAMA_MODEL`
  - An LLM API key for `--evaluate-batch` (synchronous parallel evaluation). Free-tier options: `GEMINI_API_KEY`, `GROQ_API_KEY`. Pay-as-you-go open-weight options: `DEEPINFRA_API_KEY`, `OPENROUTER_API_KEY`, `DEEPSEEK_API_KEY`. Frontier paid: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`. See the "Which provider should I pick?" section below for choosing among them.

---

## Setup (one-time)

Setup is two steps: **install the pipeline**, then **create your profile**.

### Step 1 — install

```bash
./setup.sh
```

The setup script:
1. Creates a Python 3.12 virtual environment and installs dependencies (pipeline + local UI)
2. Clones career-ops into `./career-ops/`
3. Installs the Node dependencies (career-ops + pipeline)
4. Copies `.env.example` → `.env` and `config/search.example.yml` → `config/search.yml`, and creates `resumes/` and `output/`

It does **not** ask for your details — you create your profile in step 2. Its last lines name that step for your machine (see the rule below), or the run line when a profile already exists.

**On Windows**, install Git for Windows, Python 3.12 from python.org and Node.js 22.19+ (see [Prerequisites](#prerequisites)), then open **Git Bash** from the Start menu, `cd` into your clone (Git Bash spells `C:\Users\you\Millhand` as `/c/Users/you/Millhand`) and run the same `./setup.sh`. Every `./setup.sh`, `./run.sh` and `./run-ui.sh` command in this guide is then the same on Windows, macOS and Linux; the one path that differs is the venv's interpreter, `.venv/Scripts/python.exe` where macOS and Linux have `.venv/bin/python`. There are no PowerShell versions of the scripts any more — one set of scripts instead of two kept in step — so there is no execution-policy step either. WSL works too, since it is Linux, but you don't need it.

### Step 2 — create your profile

Your profile (CV + candidate details + `searches:` config) is generated from your resume and a few answers. **Which path depends on where the pipeline will run:**

- **Scheduled cloud runs → Option A**, the browser wizard. It writes your profile to your private repo's GitHub secrets, and it uses the GitHub CLI to do it, so it needs `gh` installed and signed in. Without `gh` the wizard walks every step and then cannot save anything, not even the local profile.
- **Local runs only → Option B**, the terminal prompts. No GitHub CLI needed. You can also skip this step: `./run.sh` starts Option B for you on a first run with no profile.

`setup.sh` applies this rule when it finishes: it prints Option A when `gh` is installed and signed in, and Option B when it isn't.

#### Option A — guided wizard in the browser (for cloud runs)

The wizard generates your profile **and** writes it to your private repo's GitHub secrets, so it's the path to use if you want the scheduled cloud automation.

1. **Install the GitHub CLI** ([cli.github.com](https://cli.github.com)) and sign in: `gh auth login`. The wizard needs it to write the cloud secrets; if you'll run locally only, use Option B instead.
2. **Launch the UI from a clone of your private copy.** `gh` writes secrets to whatever repo the launch directory points at, so run the wizard from inside your private copy (see [Cloud automation](#cloud-automation-github-actions) for how to create it). Override the target with `JOB_SEARCH_REPO=owner/name`.
3. **Start the UI and open the wizard:**
   ```bash
   ./run-ui.sh
   ```
   Open http://localhost:8000 and click **⚙ Setup**. The status line up top shows the target repo, its visibility, and whether it's already configured.
4. **Walk through the steps:**
   - **Resume** — upload your resume as Markdown, DOCX, ODT, or PDF. Text is extracted locally; the About step is auto-filled from it. Optionally add résumé-tailoring instructions — type them, or **Import from file** (Markdown, text, DOCX, ODT or PDF, capped at 8,000 characters) to fill the box for review before you save
   - **About you** — name, email, location, optional phone / LinkedIn / GitHub / website
   - **Roles & compensation** — target roles, roles to avoid, target / minimum comp, location flexibility
   - **Search settings** — locations (`City, ST` pairs stay together; put "Remote" in a chunk for a remote pass), distance, recency (`hours_old`), max results, job boards, and an optional easy-apply pass (runs in the same once-a-day cloud run as every other pass)
   - **Career narrative** *(optional, improves evaluations)* — transition story, deal-breakers, portfolio
   - **AI evaluation provider** — pick a provider and paste its API key (piped straight to a GitHub secret; never logged or stored locally). Gemini users also get the free-tier boxes here: tick "I'm on the free tier" and paste your project's RPM / TPM / RPD from [aistudio.google.com/rate-limit](https://aistudio.google.com/rate-limit), and both local and cloud runs pace themselves to those numbers instead of 429-ing
   - **Daily digest** — where each run's results should be delivered: a Discord webhook URL, an email address, or both (see [The daily digest](#the-daily-digest))
   - **Local settings** — your [agent CLI](#choosing-an-agent-cli) and [submit policy](#applying-to-jobs), the handoff folder, and a **Register browser bridge** button that sets up Playwright for whichever CLI you picked. Press **Save to .env** if you change anything here: the final save doesn't write this step, and Review marks what you left unsaved
   - **Review & submit** — generates the profile artifacts locally and, when `gh` targets a **private** repo, writes them plus your API key as encrypted GitHub secrets. It refuses to write to a public repo. On the last step the **Finish** button returns you to the triage UI.

#### Option B — terminal prompts

Generates the profile **locally only** — no GitHub secrets are written (use this for local runs, or run it before adding cloud secrets by hand):

```bash
node setup-profile.mjs
```

You'll be prompted for:
- Your resume path (auto-detected if present in `resumes/`)
- Target roles and roles to avoid (comma-separated)
- Compensation expectations (target / minimum)
- **Locations to search** (comma-separated, smart-parsed for `City, ST` pairs; e.g. `"US Remote, Dallas, TX, Fort Worth, TX"` → three passes)
- **Distance** (in miles) from each non-remote location
- **How recent** results should be (`hours_old`, default 24)
- **Max results** per site per search term (default 100)
- **Which job boards** to scrape — Indeed and/or LinkedIn, the only two supported boards (Glassdoor/ZipRecruiter are Cloudflare-blocked; Google Jobs drops connections that crash the scraper)
- Whether to include an **easy-apply pass** (runs in the same once-a-day cloud run as every other pass)
- Whether to search the **career-ops Map** too: jobs from employers' own hiring pages. Off unless you say yes, because it sends your job titles, your country and a date to career-ops' server ([README](README.md#the-career-ops-map-a-third-source-off-by-default))

### What setup produces

Either path creates / rewrites:
- `career-ops/config/profile.yml` — your candidate profile
- `career-ops/cv.md` — your CV in markdown
- `career-ops/modes/_profile.md` — your career narrative and deal-breakers
- `career-ops/config/tailoring.md` — your résumé-tailoring instructions, when you gave any (the wizard only; every résumé tailor reads it, and job evaluation never sees it — a copy set up earlier keeps them in `profile.yml` until its next wizard Save moves them)
- `config/search.yml` — `searches:` block regenerated from your locations; `filter:` / `screen:` blocks preserved

The wizard (Option A) also saves your uploaded resume under its own extension — `resumes/resume.md` / `.docx` / `.odt` / `.pdf` — plus `resumes/resume.txt` (the extracted text used for keyword scoring). A Markdown resume is the source of truth: it seeds `career-ops/cv.md` as written, and a PDF of it is rendered to `resumes/rendered/resume.pdf` — the file the browser agent uploads for a role with no tailored copy, re-rendered on the next Save or handoff run after you edit the Markdown. Without LibreOffice that render fails and the wizard says so; install it, or put your own PDF or DOCX export beside the Markdown as `resumes/resume.pdf` or `resumes/resume.docx`. Option B reads the resume path you point it at.

To re-run profile setup at any time, re-open the wizard or run `node setup-profile.mjs`. Re-running rewrites the `searches:` block from scratch.

You're now ready to [run the pipeline](#run-the-pipeline) locally, or to enable the [cloud automation](#cloud-automation-github-actions).

---

## Configure your search

Edit `config/search.yml`:

```yaml
searches:
  - name: "my search"            # used by --only-pass to select this entry
    search_terms:
      - "software engineer"
    sites: [indeed, linkedin]     # the only supported boards (others are blocked or crash the scraper)
    location: "Dallas, TX"
    results_wanted: 100          # 100 is typical; bigger numbers are slow
    hours_old: 24
    linkedin_fetch_description: false  # screen stage backfills the JD instead

filter:
  target_titles:
    - "software engineer"
    - "backend engineer"
  negative_titles:
    - "senior"
    - "staff"
  min_score: 5
  remote_requires_mention: true    # default; see below

screen:
  liveness: true                 # recommended — also enables pre-screen dedup + JD backfill
  liveness_timeout: 8
```

`remote_requires_mention` (on by default) is worth knowing about if you search a
remote pass. A board's "remote" flag comes from a checkbox the employer ticked,
not from the job description, so a remote search returns plenty of roles that are
plainly on-site two states away — and because they look remote, no location filter
stops them. With the guard on, a role flagged remote whose description never
mentions remote work is treated as on-site: it's dropped if only your remote pass
found it, and kept if it's within reach of one of your local passes. Dropped rows
are listed in the run log and written to `output/remote-dropped.csv`, so you can
check what it took. It can't catch everything — a genuinely remote posting that
says "must reside in South Carolina" mentions remote and passes, and that one is
for the evaluator to read.

`linkedin_fetch_description: true` makes JobSpy fetch each LinkedIn JD individually during scrape — a sequential per-job request that can take hours on 1000+ results. Keep it `false`; the screen stage backfills LinkedIn descriptions via LinkedIn's public guest job-posting endpoint (full JD, no login wall) for the small set of jobs that survive filtering.

---

## Run the pipeline

Two evaluation modes, pick one:

```bash
# Interactive CLI agent (whichever BATCH_CLI names; OpenCode by default)
./run.sh --batch

# Synchronous API evaluation (auto-detects provider from env keys; Gemini free tier is fine)
./run.sh --evaluate-batch
```

This runs five stages in sequence, then evaluates:

| Stage | What it does |
|-------|--------------|
| Scrape | Hits job boards, writes `output/jobs.csv` |
| Filter | Scores by keyword + title match using precompiled regex alternations; writes `output/filtered_jobs.csv` |
| Screen | *(opt-in via `screen.liveness: true`)* Pre-dedups against scan-history before HTTP fetch; drops expired/filled postings; backfills missing LinkedIn descriptions; re-checks the remote guard on the backfilled JDs; records dead URLs as `screened-dead` and far-away "remote" ones as `screened-offsite` |
| Bridge | Pushes new jobs into `career-ops/data/pipeline.md`, deduped against scan-history + applications.md |
| Batch prep | Writes `career-ops/batch/batch-input.tsv` and `batch/jds/{id}.txt` |

`--batch` is the interactive CLI path and runs after the pipeline stages; `--evaluate-batch` is the synchronous API path. They aren't mutually exclusive.

Results land in:
- Reports → `career-ops/reports/{num}-{company}-{date}.md`
- Tracker lines → `career-ops/batch/tracker-additions/{id}.tsv` (merged into `applications.md` by `node merge-tracker.mjs`, which the batch evaluator/retriever runs automatically)

---

## Evaluation options

### `--batch` — interactive CLI agent

```bash
./run.sh --batch
```

Invokes `career-ops/batch/batch-runner.sh` using the CLI `BATCH_CLI` names — default `opencode`, which is free; see [Choosing an agent CLI](#choosing-an-agent-cli). Runs locally, so the agent can read files, call WebSearch, and generate PDFs.

```bash
# Pick a model for whichever CLI is configured
AGENT_MODEL=google/gemini-3.1-flash-lite ./run.sh --batch

# Or a local Ollama model (OLLAMA_MODEL is the older name, and wins on this path)
OLLAMA_MODEL=qwen2.5:32b ./run.sh --batch
BATCH_CLI=claude OLLAMA_MODEL=qwen2.5:32b ./run.sh --batch
```

State persists in `career-ops/batch/batch-state.tsv` — safe to interrupt and resume.

### `--evaluate-batch` — synchronous API (multi-provider)

```bash
./run.sh --evaluate-batch                              # auto-detect provider
./run.sh --evaluate-batch --batch-provider gemini      # explicit
./run.sh --evaluate-batch --batch-concurrency 5        # more parallel workers
./run.sh --evaluate-batch --retry-abandoned            # re-queue abandoned jobs
```

A job that fails is re-queued on the next run. One whose answer the model cut off or refused fails the same way every time, so after three such runs it is marked `abandoned` and the run prints an `ABANDONED` line naming it. Until they are retried, the daily digest counts them on its health line (`· 2 abandoned`) and says how to bring them back. Rate limits and outages do not count toward the three, and neither does a run where most jobs failed the same way, some for the first time (that is the run's problem, not the jobs'). A run where every evaluation failed exits with an error, and the daily digest names it, so a dead API key shows up the same day. A run whose first jobs all fail the same way, with nothing evaluated (a bad key, a wrong model ID), stops after three of them and leaves the rest queued. `--retry-abandoned` gives abandoned jobs a fresh three; in the cloud, run **Daily Job Pipeline** by hand (Actions → Run workflow) with **Re-queue evaluations abandoned after repeated failures** ticked.

Provider auto-detection order: Gemini → Groq → DeepInfra → OpenRouter → DeepSeek → OpenAI → Anthropic. The first one with a configured API key wins. Override with `BATCH_PROVIDER`.

| Provider | Env var | Default model | Cost | Notes |
|---|---|---|---|---|
| Anthropic | `ANTHROPIC_API_KEY` | `claude-haiku-5-5` | Paid, low per token (Claude Max, Ultra and Team plans' monthly API credits cover it) | Closed-weights, established reputation for structured-output tasks. `ANTHROPIC_EFFORT` (`low`, `medium` or `high`) sets how much the model thinks before answering — thinking is billed as output, so it is the cost knob. |
| OpenAI | `OPENAI_API_KEY` | `gpt-4o-mini` | Frontier paid (mini is cheaper) | Closed-weights. `gpt-4o-mini` is competitively priced; `gpt-4o` is frontier-tier. |
| Gemini | `GEMINI_API_KEY` | `gemini-2.5-flash` | Free tier with per-model RPD ceilings | Check your per-model limits at aistudio.google.com/rate-limit. Default model has a low RPD (~20/day); `gemini-3.5-flash-lite` allows 500, and is what ⚙ Setup gives the cloud daily when you leave the model blank. The batch run warns if a run would exceed that. |
| Groq | `GROQ_API_KEY` | `llama-3.3-70b-versatile` | Free tier with tight TPM ceiling | Fast inference, but the per-minute token limit binds tightly on our large prompts — best for small runs. |
| DeepInfra | `DEEPINFRA_API_KEY` | `deepseek-ai/DeepSeek-V4-Flash` | Pay-as-you-go (cheaper than frontier) | Hosted open-weight models. Pricing typically a fraction of frontier API rates per token. |
| OpenRouter | `OPENROUTER_API_KEY` | `meta-llama/llama-3.3-70b-instruct` | Pay-as-you-go (varies by model) | Meta-aggregator — one key, switch models via `BATCH_MODEL`. Pricing varies by which backend model you select. |
| DeepSeek | `DEEPSEEK_API_KEY` | `deepseek-chat` | Pay-as-you-go (cheaper than frontier) | DeepSeek's first-party API — cheaper than DeepInfra hosting the same open weights. Sign up at platform.deepseek.com. |
| Ollama | `OLLAMA_BASE_URL` | `qwen2.5:32b` | Free (you operate the server) | Local self-hosted. Not reachable from GHA cloud workflow without exposing the server publicly. |
| Claude Code (`claude-code`) | none: your `claude` sign-in | `claude-opus-5-6` | Your Claude plan (Pro, Max or Team) | Never auto-detected; your own machine only. Draws on the plan's usage limit and stops the run there. See [Using your Claude plan](README.md#using-your-claude-plan-instead-of-an-api-key). |

For current per-token pricing, check each provider's pricing page — rates change too often to enumerate here reliably.

### Which provider should I pick?

There are three real factors to weigh: **cost**, **output quality**, and **operational reliability** (rate limits, uptime, deprecation cadence). No single provider wins on all three; pick based on what matters most for your situation.

- **Just trying things out / learning the pipeline.** Pick something with established output consistency so you can tell pipeline problems from LLM problems. Anthropic (`claude-haiku-5-5`) or OpenAI (`gpt-4o-mini`) are good defaults — they cost money but you only need a few dollars to validate end-to-end.
- **Free, small daily volume.** Gemini's free tier handles small runs (~20 evaluations/day on the default model, ~500/day with `BATCH_MODEL=gemini-3.5-flash-lite`, ~2,400/day with `gemma-4-26b-a4b-it`, which is about nine times slower — its 14,400 requests/day is held down by a 16K tokens/minute budget). Check your specific per-model limits before relying on a number — `python -m pipeline.gemini_limits --show` prints what is in effect — and the batch run warns if a run would exceed it.
- **Free, willing to navigate quotas.** Groq's free tier is fast but the TPM ceiling is tight against our large prompts. Workable for small runs, not for daily 100+ job evaluations.
- **Active job search, cost matters at scale.** Hosted open-weight providers (DeepInfra, OpenRouter) typically run a fraction of frontier API per-token rates. Worth using after you've validated the pipeline against a frontier baseline so you know what "good output" looks like — open-weight models like Llama 3.3 70B are capable but occasionally weaker on the more nuanced report sections.
- **A/B testing several models.** OpenRouter — single API key, dozens of backends accessible via `BATCH_MODEL`.
- **You already pay for a Claude plan.** `TAILOR_PROVIDER=claude-code` puts tailored résumés on it and leaves evaluation where it is; `BATCH_PROVIDER=claude-code` moves evaluation and cover letters too. It shares the usage limit with your own Claude sessions, so for a large daily scrape an API provider is the better fit.
- **Maximum control / data stays local.** Ollama for local runs. Or set `OPENAI_BASE_URL` to point the `openai` provider at your own vLLM / TGI / LM Studio endpoint.

Override the model with `BATCH_MODEL=...` in `.env` or `--batch-model <name>`.

---

## Applying to jobs

Evaluating is where the pipeline stops. Applying is a separate, explicit step, and
**nothing is ever submitted on your behalf without your say-so.**

```bash
./run.sh --skip-scrape --skip-filter --handoff        # or the UI's 🤝 Hand off button
```

That writes one *work-order* per site into `output/handoff/` — such as
`next-roles-other.jsonl`, each with a readable `.md` twin — holding that site's
best-scoring roles with the posting link, the score and (with `--handoff-tailor`)
a tailored résumé. You hand a file to a browser agent, which works down the list
in your own browser.

**No agent applies on LinkedIn or Indeed**, since both forbid automating an
application, even one you submit yourself (README, "Why LinkedIn and Indeed are by
hand"), **or on a form known to check for bots**, such as Greenhouse's, Ashby's or
Lever's. For a role found on LinkedIn or Indeed the agent gets the employer's own
posting when the build finds one it may use. You send the rest yourself, with the
📋 Apply kit on each card.

### What happens at the Submit button — your call

By default the agent opens the posting, fills the form, checks it against your
profile, and **stops**, marking the row `ready-to-submit`. You open it, read what
it wrote, click Submit yourself, and set the row to `applied`. Until you do, that
role reappears at the **top** of its board's next work-order, under a heading that
says *"Waiting for you: form filled — open it, check it, click Submit"* — so a
half-finished application can't quietly get lost.

`HANDOFF_SUBMIT_POLICY` in `.env` (or the wizard's Local settings step) changes
that:

| Policy | What the agent does |
|---|---|
| `stop-before-submit` *(default)* | Fills and reviews every application, stops before Submit, records `ready-to-submit`. You click Submit and record `applied`. |
| `submit-all` | Submits everything it prepares. |

The other statuses the agent writes back are `claimed` (in progress), `handoff`
(blocked on something only you can do — a login, a CAPTCHA, a verification code)
and `skip:<reason>`. Anything recorded is remembered across every board, so a role
you applied to on LinkedIn never comes back on Indeed — except `ready-to-submit`,
and a `claimed` row nothing else replaced: that is forgotten after 12 hours
(`HANDOFF_CLAIM_TTL_HOURS`), so the roles of a session that crashed come back.

The work-order goes by the statuses on your board, whether or not you have pushed
them: a role you marked Applied there isn't offered.

### Choosing an agent CLI

`BATCH_CLI` picks the agent CLI used for applying and for `--batch` evaluation.
Free options come first, and the default needs no API key at all:

| CLI | Tier | What that means | Install |
|---|---|---|---|
| `opencode` — OpenCode **(default)** | free | Its Zen gateway's rotating free hosted models need no key at all, but [some keep or train on what they are sent](https://opencode.ai/docs/console/models/), which is your CV and profile, and OpenCode picks one unless you do: [choose one first](README.md#opencodes-free-models-and-your-data). Or bring a free AI Studio Gemini key (`gemini-3.1-flash-lite`, ~500 requests/day ≈ 6–12 prepared applications; Google may use those prompts too). A paid Anthropic or OpenAI key plugs into the same CLI, so this is also the upgrade path. | `curl -fsSL https://opencode.ai/install \| bash` (or `npm install -g opencode-ai`) |
| `agy` — Antigravity CLI | free | Google's successor to Gemini CLI for individuals. The free Individual tier has a **weekly** agent quota (small — reports of ~20 requests/day and multi-day cooldowns), so expect a few prepared applications a week, not a day. Google may use your prompts — which include your profile — to improve its products unless you opt out in Antigravity's privacy settings. **Apply only:** career-ops' batch runner can't run it at the version this copy pins, so `--batch` refuses it before the scrape. Name another CLI in the shell for that run (`BATCH_CLI=opencode ./run.sh --batch`, plus `AGENT_MODEL` if yours names a model for `agy`), which leaves `.env` — and the CLI that applies for you — as it is, or use `--evaluate-batch`. | `curl -fsSL https://antigravity.google/cli/install.sh \| bash` (Windows, in PowerShell: `irm https://antigravity.google/cli/install.ps1 \| iex`) |
| `gemini` — Gemini CLI | free | Google stopped serving **personal logins** on 2026-06-18; the CLI still runs on a `GEMINI_API_KEY` from AI Studio at the API's free-tier limits. The launcher starts it on `gemini-3.1-flash-lite` (~500 requests/day) because the CLI's own default Flash model gets ~20 a day on a free key. Free-tier prompts may be used to improve Google's products. | `npm install -g @google/gemini-cli`, then put a key from [aistudio.google.com](https://aistudio.google.com) in `.env` |
| `claude` — Claude Code | paid | A Claude Pro subscription or API credits; no free tier. The strongest at driving a browser through a long application form. | `npm install -g @anthropic-ai/claude-code` |
| `qwen` — Qwen Code | paid | The free login ended 2026-04-15, so it needs a paid API key now. | `npm install -g @qwen-code/qwen-code` |

Run these from the repo root with the venv's python — `pipeline` is found by the
working directory, not installed, and on Windows a bare `python` often reaches
the Store stub:

```bash
.venv/bin/python -m pipeline.agent_cli --list          # ids, tiers, and what's installed
.venv/bin/python -m pipeline.agent_cli --check         # is the one I configured usable?
.venv/bin/python -m pipeline.agent_cli --register-mcp  # give it Playwright, so it can drive a browser
```

On Windows, `.venv/Scripts/python.exe` instead — a Windows venv keeps its
interpreter there and has no `bin/`. Or skip the terminal: the Setup
wizard's **Local settings** step has a **Register browser bridge** button that
does the last one for the CLI you picked.

`--register-mcp` is the one command that covers every CLI (some take a `mcp add`
command, some want an entry merged into a config file). It's safe before the CLI
is installed — you get the install line instead of an error — and safe to run
twice. `setup.sh` runs it for every CLI already on your PATH.

---

## Selecting specific search passes

Three mutually-exclusive flags subset the `searches:` in your config:

- `--only-pass "name1,name2"` — explicit name match (case-insensitive). Errors on no match, so it catches typos like `--only-pass "easyy apply"`.
- `--easy-apply-only` — only passes with `easy_apply: true`. Clean no-op if none configured.
- `--no-easy-apply` — only passes without `easy_apply: true`.

```bash
./run.sh --evaluate-batch --only-pass "easy apply"
./run.sh --evaluate-batch --no-easy-apply
```

These flags are for ad-hoc local runs. The daily cloud workflow runs **every** pass once a day with no selection flag, so your pass `name:` values can be anything.

---

## Skip flags

```bash
./run.sh --skip-scrape           # reuse existing output/jobs.csv
./run.sh --skip-filter           # reuse existing output/filtered_jobs.csv
./run.sh --skip-screen           # skip liveness + JD backfill (and pre-screen dedup)
./run.sh --skip-bridge           # don't push to career-ops
./run.sh --skip-batch-prep       # don't update the evaluation queue

# Re-run evaluation only (skip the full pipeline)
./run.sh --skip-scrape --skip-filter --skip-screen --skip-bridge --skip-batch-prep --evaluate-batch
```

> **What `--skip-scrape` reuses may be empty.** A scrape that returns zero rows
> truncates `output/jobs.csv` instead of leaving the previous run's rows to be
> re-processed as today's. A rate-limited run looks the same as a genuinely empty
> one — JobSpy returns no rows rather than raising, and the run exits 0 — so if a
> re-drive produces nothing, check whether `output/jobs.csv` is 0 bytes. To tell a
> throttle from a real empty day, look further up the same log: JobSpy logs
> `429 Response - Blocked by LinkedIn for too many requests` or Indeed's
> `responded with status code: 403` when a board turns it away. `--skip-filter` and
> `output/filtered_jobs.csv` carry the same caveat.

---

## Cloud automation (GitHub Actions)

The repo ships two scheduled workflows, one that is scheduled only when you opt in, three manual (`workflow_dispatch`) ones, and `tests.yml` on pull requests. **They refuse to run unless your fork is private.** Every job carries a `timeout-minutes` well under GitHub's 360-minute default, because those minutes come out of a monthly budget — see [Running it for free](#running-it-for-free). See the README's [Using this template](README.md#using-this-template) section for setup.

| Workflow | Schedule | What it does |
|---|---|---|
| `daily-pipeline.yml` | Noon UTC | Runs **every** search pass (including any `easy_apply: true` pass) once a day, then sends the [daily digest](#the-daily-digest) — including when the run failed. |
| `gc-actions-storage.yml` | Sundays 03:30 UTC | Prunes old artifacts and workflow run logs, which share your account's Actions **storage** quota. |
| `edit-tracker.yml` | Manual (`workflow_dispatch`) | Replaces `applications.md` in the cache with a base64 blob — for status edits without committing the file. |
| `export-reports.yml` | Manual (`workflow_dispatch`) | Packages the **full** report history, plus the current tracker, from the cache as one download. Run it when setting up a new machine or attaching a board, or after going longer than the 7-day artifact retention without a Refresh: the UI's next Refresh copies in the reports it is missing by itself (only those, never over a file it has). |
| `seed-reports.yml` | Manual (`workflow_dispatch`) | The mirror: repairs the cache's `reports/` from past artifacts. Writes to the state cache, so it shares a concurrency group with the daily and `edit-tracker` — dispatch it during a pipeline run and it queues behind it rather than overwriting it. |
| `update-from-template.yml` | Mondays 04:00 UTC *(opt-in)*, or manual | Merges the upstream template's latest `main` into your copy. The weekly run happens only if the repository variable `AUTO_UPDATE_FROM_TEMPLATE` is `true` — the wizard's "Keep my copy updated weekly" box. An update that changes a workflow file needs a token or your computer: see the README's [Pulling updates](README.md#pulling-updates-from-the-template-later). |

All runtime state (scan-history, applications.md, pipeline.md, batch state, and the accumulated `reports/`) lives in `actions/cache`. Each run additionally uploads **its own** new reports plus the current tracker as an `actions/upload-artifact` (7-day retention) — a per-run delta, not the whole history, so artifact storage stays bounded however long the pipeline has been running. The artifact also carries the job descriptions of that run's roles scored 4.0 or higher and of your best open ones, up to 300 (posting text, verbatim), with the employer's own link for the Indeed ones, which Refresh keeps in each role's apply kit. To pull the whole history down once (new machine, or a long gap between Refreshes), run **Export Reports**; the next Refresh fills in the missing reports from it. No user data is ever committed. Every workflow that *writes* that cache — the daily, `edit-tracker`, `seed-reports` — shares one concurrency group, so they queue rather than overwriting each other; only one run may be queued at a time, so a second dispatch while one is waiting cancels the waiting one.

---

## The daily digest

You shouldn't have to open the Actions tab to find out whether anything happened.
After every cloud run — success or failure — one message names the roles worth
your attention: score, the evaluator's verdict (`Apply` / `Consider` /
`Research first`), the reasoning in a line, a link straight to the posting, and
the full reports attached as one file. A failed run gets a single line saying so,
with a link, plus the error when every evaluation failed (an expired API key, say).
A run where nothing scored high enough gets a one-line heartbeat, so
silence always means something is broken rather than "a quiet day".

**Discord, in about two minutes:**

1. In your Discord server: **Server Settings → Integrations → Webhooks → New
   Webhook**.
2. Choose the channel it should post to, then **Copy Webhook URL**.
3. Paste it into the Setup wizard's **Daily digest** block, or add it by hand as
   the repository secret `DIGEST_DISCORD_WEBHOOK` (**Settings → Secrets and
   variables → Actions**).

**Email instead, or as well:** `DIGEST_EMAIL_TO` plus `DIGEST_SMTP_HOST`,
`DIGEST_SMTP_PORT` (587, STARTTLS), `DIGEST_SMTP_USER`, `DIGEST_SMTP_PASS`. Gmail
needs an **App Password** with 2-step verification on — your normal password will
not work. `From` defaults to the SMTP user.

Either channel alone is enough; an unset one is skipped. Tuning lives in
repository **variables** and every one has a working default: `DIGEST_MIN_SCORE`
(4.0), `DIGEST_LIMIT` (10), `DIGEST_ALWAYS`, `DIGEST_ATTACH_REPORTS`,
`DIGEST_NEXT_STEP`. To see what it would send without sending it — `--manifest`
is required, because the digest reports what is new *since* that snapshot, and
blanking the two channel variables is what guarantees nothing goes out (`.env` is
loaded, so a webhook set there would otherwise be used):

```bash
# before the run
python -m pipeline.run_artifact snapshot --root career-ops \
  --manifest /tmp/manifest.json --delta reports
# after it
DIGEST_DISCORD_WEBHOOK= DIGEST_EMAIL_TO= \
  python -m pipeline.daily_digest --root career-ops \
  --manifest /tmp/manifest.json --dump /tmp/digest.json
```

---

## Running it for free

The defaults cost nothing: GitHub Actions' free minutes, Gemini's free API tier
for evaluation, a Discord webhook for delivery, a free agent CLI for applying.
The ceilings that actually bite:

- **Evaluation capacity is about 500 a day** on `gemini-3.5-flash-lite`, the model
  ⚙ Setup gives your daily run when you leave the Gemini model blank — more than
  twice what a daily scrape usually produces.
- **Actions minutes are the real limit.** The Free plan gives **2,000 Linux
  minutes a month per account** (not per repository), shared by every private
  copy of this template under it, and what makes a run long is pacing — so a
  copy's cost is its model's pace times its volume. `gemini-3.5-flash-lite` is
  paced by its 15 requests a minute: two copies measured over a month at 64–110
  evaluations a run took about 10 minutes a run on average (7–8 at the median),
  about **345 billed minutes a month each** once GitHub's per-job rounding and
  the maintenance workflows are counted — both together about a third of the
  budget. Count minutes, not copies.
- **`gemma-4-26b-a4b-it` gets through more in a day, but slowly**: roughly 2,400
  evaluations, at about 1.7 a minute, because its tokens-per-minute budget binds
  first. Use it for a queue of more than 500 on your own machine, not for the
  daily: there 160–190 evaluations take **95–115 minutes**, ~3,000 a month, which
  does not fit even alone, and GitHub stops the job at 150 minutes.
- **A copy keeps the model it saved**, and a blank model used to mean Gemma. If
  your digest projects too many minutes, look at the repository variable
  `BATCH_MODEL` (Settings → Secrets and variables → Actions → **Variables**): if
  it names a Gemma model, change it to `gemini-3.5-flash-lite`.
- **For shorter runs, use your own rate limits.** The built-in table is a
  hand-copied snapshot of the free tier and is only a fallback. Put your
  project's real numbers from
  [aistudio.google.com/rate-limit](https://aistudio.google.com/rate-limit) into
  the wizard's RPM / TPM / RPD boxes — they're usually more generous, and a looser
  per-minute limit is a shorter run at the same quota. Otherwise, shrink the run:
  fewer search passes, a smaller `results_wanted`, a higher `min_score`.
  `python -m pipeline.gemini_limits --show` prints what's in effect and which
  limit is binding.
- **The digest does the arithmetic for one copy**, quoting each run's minutes and
  the monthly projection at that pace, and warning inside the last 10%. It can't
  see your other copies under the account: add their projections together, and
  leave a little room for the maintenance workflows the projection leaves out
  (12–15 minutes a month per copy in that measurement).

Paying, in the order it's worth it: a paid evaluation key removes the pacing and
with it most of the minutes problem; paid Actions minutes remove the budget; a
paid agent CLI is better at long application forms. None is required.

---

## Key files

```
Millhand/
├── config/search.yml            # Search terms, filter rules, screen settings
├── .env                         # Paths and model/provider overrides
├── output/
│   ├── jobs.csv                 # Raw scrape output
│   ├── filtered_jobs.csv        # After filter (and screen if enabled)
│   └── _keywords.json           # YAKE cache keyed by resume sha
└── career-ops/
    ├── config/profile.yml       # Your candidate profile
    ├── cv.md                    # Your CV
    ├── modes/_profile.md        # Career narrative and deal-breakers
    ├── data/
    │   ├── pipeline.md          # Jobs queued for evaluation
    │   ├── scan-history.tsv     # Dedup record (added, screened-dead, screened-offsite, repeat)
    │   └── applications.md      # Your application tracker
    ├── batch/
    │   ├── batch-input.tsv      # Evaluation queue
    │   ├── batch-state.tsv      # Interactive --batch progress (resumable)
    │   ├── batch-api-state.json # --evaluate-batch state
    │   ├── jds/                 # Cached job descriptions
    │   └── tracker-additions/   # Pending tracker lines (merged by merge-tracker.mjs)
    └── reports/                 # Full A–G evaluation reports
```

---

## Environment variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `CAREER_OPS_PATH` | `./career-ops` | Path to career-ops directory |
| `RESUME_PATH` | auto-detected | Path to your resume (Markdown / DOCX / ODT / PDF). Unset → auto-discovers `resumes/resume.{md,pdf,docx,odt}`, Markdown first. A `.txt` sibling, if present, is used directly and skips extraction. |
| `SEARCH_CONFIG` | `config/search.yml` | Path to search config |
| `BATCH_CLI` | `opencode` | The agent CLI that applies for you and runs `--batch`. `python -m pipeline.agent_cli --list` prints the ids, tiers and what's installed. |
| `AGENT_MODEL` | per-CLI | Model the agent CLI starts with, in `--batch` and in the commands the UI's career skills give you (not in a session you start yourself). Unset, each CLI uses its own — except `gemini`, which gets one with a workable free-tier quota. With `opencode`, [choose one](README.md#opencodes-free-models-and-your-data): its default can be a free model that keeps or trains on your CV. |
| `HANDOFF_SUBMIT_POLICY` | `stop-before-submit` | What the browser agent does at the Submit button: `stop-before-submit` or `submit-all`. No agent applies on LinkedIn or Indeed. |
| `HANDOFF_OUT_DIR` | `output/handoff` | Where the per-board work-orders are written. |
| `BATCH_PROVIDER` | auto-detect | LLM provider for `--evaluate-batch` (overrides detection) |
| `BATCH_MODEL` | per-provider default | Model name for `--evaluate-batch` |
| `OLLAMA_MODEL` | unset | Older, `--batch`-only name for the agent CLI's model (e.g. `llama3.1:70b` against a local Ollama server). When set it wins over `AGENT_MODEL` on that path; unset, `--batch` takes `AGENT_MODEL`, else whatever the registry or the CLI itself would start on. |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Ollama endpoint for `--evaluate-batch --batch-provider ollama` |
| `GEMINI_API_KEY` / `GROQ_API_KEY` / `DEEPINFRA_API_KEY` / `OPENROUTER_API_KEY` / `DEEPSEEK_API_KEY` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` | — | LLM provider keys. Auto-detect order: Gemini → Groq → DeepInfra → OpenRouter → DeepSeek → OpenAI → Anthropic. |
| `OPENAI_BASE_URL` | OpenAI default | Escape hatch — point the `openai` provider at any OpenAI-compatible endpoint (local vLLM, custom proxy, etc.) |
| `SKILL_PATH_DEFAULT` | `ask` | Default path for career-ops skills run from the triage UI (résumé tailoring, etc.): `ask` (pick each time), `api` (always the provider call), or `cli` (always hand off to your agent). See the [README UI section](README.md#running-career-ops-skills-from-the-ui). |
| `UI_LAN` / `UI_PASSWORD` / `UI_ALLOWED_HOSTS` | off | Serve the triage UI to your home network. `UI_PASSWORD` is required under `UI_LAN`; see the [README](README.md#triaging-from-your-phone-lan-mode). |
| `DIGEST_*` | — | Daily digest delivery and thresholds — repository secrets and variables in the cloud, `.env` for a local `python -m pipeline.daily_digest`. See [The daily digest](#the-daily-digest). |
| `GEMINI_FREE_TIER` / `GEMINI_LIMITS_FILE` | off / `config/gemini-limits.json` | `GEMINI_FREE_TIER` paces and caps requests to your Gemini free-tier limits instead of 429-ing. The limits file is read whenever it exists, whether or not that is on — your numbers win per model over the baked table, which also moves what `--show` and the model recommendation say. The Setup wizard writes both, and the same numbers reach the cloud. |
