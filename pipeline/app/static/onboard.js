"use strict";

// Guided onboarding wizard. Collects a resume + preferences, then POSTs
// multipart to /api/onboard, which generates the profile artifacts and writes
// them as GitHub secrets.

// ── Who the page is for ──────────────────────────────────────────────────────
// /api/capabilities' `mode` (an open read). `local` and `admin` get the whole
// wizard. A hosted board's `owner` gets it without what is the server's own:
// every element marked data-local-only (the Local settings step, the Danger
// zone) and every control in `refused_fields`, and reads the data-hosted
// wording. `lan` — a phone on `run-ui.sh --lan`, another sign-in on a hosted
// board — is refused every request this page makes, so it gets the server's
// reason and no form (lockWizard). Unknown (an older server, a failed ask)
// reads as local: the page as it was, and the server still refuses whatever
// this caller may not do.
let pageMode = {};
const ownerPage = () => pageMode.kind === "owner";
const hostedPage = () => pageMode.kind === "owner" || pageMode.kind === "lan";
// The class app.js hides with, which styles.css makes win over any display
// rule. Only applyPageMode, hideControl and lockWizard add it and nothing
// removes it (tests/test_app_static_mode.py): revealDangerZone and showStep
// set `hidden` on the same elements, and an attribute would come back.
const MODE_OFF = "mode-off";

// What the page says when a request never reached the board. Behind the
// sign-in proxy an expired session is sent to sign in: a redirect the fetch
// follows (the response is `redirected`) or one it cannot (it throws). app.js
// says the same words (tests/test_app_static_mode.py holds the two equal).
const SIGNED_OUT = "You may have been signed out — reload this page.";

class Unreachable extends Error {}

// Whether the board answers at all (any answer, a refusal included).
async function boardAnswers() {
  try {
    await boardFetch("/api/capabilities");
    return true;
  } catch {
    return false;
  }
}

// fetch, but a request that got no answer from the board is an Unreachable
// carrying the sentence to show, rather than a TypeError or a sign-in page
// parsed as the answer.
async function boardFetch(url, options) {
  let resp;
  try {
    resp = await fetch(url, options);
  } catch {
    throw new Unreachable(hostedPage() ? SIGNED_OUT
      : "Couldn't reach the server — check that it's still running, then reload this page.");
  }
  if (resp.redirected) throw new Unreachable(SIGNED_OUT);
  return resp;
}

// The wizard's two uploads are refused past these sizes, so a file is checked
// before it is sent: past the hosted proxy's own limit the answer is an HTML
// page, never a sentence. /api/onboard/load-config serves the server's numbers
// (onboard.RESUME_UPLOAD_MAX_BYTES, GUIDANCE_IMPORT_MAX_BYTES); these are the
// same until it answers (a test holds them equal).
const uploadMaxBytes = { resume: 5 * 1024 * 1024, guidance: 5 * 1024 * 1024 };
const megabytes = (bytes) => Math.floor(bytes / (1024 * 1024));

// "a", "a and b", "a, b and c".
function listWords(words) {
  return words.length < 2 ? words.join("")
    : `${words.slice(0, -1).join(", ")} and ${words[words.length - 1]}`;
}

// BATCH_MODEL may be a comma-separated failover chain (tried in order on
// overload). Python's gemini_limits._spec_models is the same split; these two
// read the field in the prefill and the save handler, which had drifted into
// separate copies of the same expression.
const leadModel = (spec) => (spec || "").split(",")[0].trim();
const isChain = (spec) => (spec || "").split(",").filter((m) => m.trim()).length > 1;

// The model an empty BATCH_MODEL box resolves to. Set when /api/onboard/providers
// loads, and read by BOTH the limits prefill and the save handler — they used to
// apply this fallback in only one of the two places, so limits typed against the
// shown default were dropped while the UI still reported "Saved".
let geminiDefaultModel = "";
// What a blank BATCH_MODEL resolves to in the CLOUD on Gemini: the server
// computes it from the limits table (/api/onboard/providers), because the
// provider default is a ~20-requests-a-day row on a free key and a day's worth
// of roles would exhaust it. Shown in the model field's hint and used as the
// model the rate-limit boxes describe when the field is left blank.
let geminiFreeTierPick = "";
// The model the three rate-limit boxes were last seeded for — see showLimits.
let limitsShownModel = null;

const form = document.getElementById("wizard");
// The steps in page order. Each is addressed by its data-name (stepNamed),
// never by position, so a step added, or skipped on a hosted board, moves no
// number anywhere else.
const steps = [...document.querySelectorAll(".step")];
const stepper = document.getElementById("steps");
const backBtn = document.getElementById("back-btn");
const nextBtn = document.getElementById("next-btn");
const submitBtn = document.getElementById("submit-btn");
// The go-ahead to replace a setup the copy has on GitHub (saveSetup).
const replaceCloudBtn = document.getElementById("replace-cloud-btn");
const cancelBtn = document.getElementById("cancel-btn");
const actionMsg = document.getElementById("action-msg");
const resumeInput = document.getElementById("resume");
const repoLine = document.getElementById("repo-line");
const statusBanner = document.getElementById("status-banner");
const reviewEl = document.getElementById("review");
const reviewRepo = document.getElementById("review-repo");

let current = 0;
// Three flags, because the wizard used to ask one question (is there a sidecar?)
// where it needed three, and answered all of them "no" for any copy set up
// outside this wizard — no prefill, and a step-0 resume gate nothing could
// satisfy, which walled off every later step (#145).
//
// "Edit" when this copy is configured BY ANY ROUTE (/api/onboard/load-config's
// `configured`): prefill, an "already set up" banner, and "Save changes" on the
// submit button instead of "Write secrets".
let editMode = false;
// A resume is already on disk, so step 0's upload is optional. Real state, not
// a proxy for it: a CLI-configured copy has one and the pipeline uses it.
let resumeOnFile = false;
// A provider key is already a GitHub secret, so the API-key field is optional.
// `null` = we couldn't ask (gh missing or unauthenticated) — see apiKeyRequired.
let providerKeyOnFile = null;
// Per-pass settings in the current search.yml that Save would drop, since it
// rewrites `searches:` from the Search step's fields. Empty for any config this
// wizard wrote; non-empty only for a hand-written one, which could not reach
// this screen before. Shown on Search AND on Review — Review is the last thing
// between the user and the flattening.
let searchDetailAtRisk = [];

// Steps this caller is not shown (data-local-only on a hosted board): the
// stepper leaves them out and navigation steps over them, so nothing that
// moves between steps has to know which.
const skippedSteps = new Set();

function stepNamed(name) {
  return steps.findIndex((s) => s.dataset.name === name);
}

// The next step from `i` in direction `dir` (+1 or -1) that this caller is
// shown, or `i` itself when there is none.
function stepAfter(i, dir) {
  for (let j = i + dir; j >= 0 && j < steps.length; j += dir) {
    if (!skippedSteps.has(j)) return j;
  }
  return i;
}

// The step indicator, numbered over the steps this caller is shown.
function renderStepper() {
  stepper.innerHTML = "";
  let n = 0;
  steps.forEach((s, i) => {
    if (skippedSteps.has(i)) return;
    const li = document.createElement("li");
    li.textContent = `${++n}. ${s.dataset.title}`;
    li.dataset.step = i;
    stepper.appendChild(li);
  });
}

function showStep(i) {
  i = Math.max(0, Math.min(steps.length - 1, i));
  // Never land on a skipped step, whoever asks for it: on to the next one
  // shown, else back to the one before.
  if (skippedSteps.has(i)) i = stepAfter(i, 1) !== i ? stepAfter(i, 1) : stepAfter(i, -1);
  current = i;
  steps.forEach((s, idx) => (s.hidden = idx !== current));
  [...stepper.children].forEach((li) => {
    const idx = Number(li.dataset.step);
    li.classList.toggle("active", idx === current);
    li.classList.toggle("done", idx < current);
  });
  backBtn.disabled = stepAfter(current, -1) === current;
  const last = stepAfter(current, 1) === current;
  nextBtn.hidden = last;
  submitBtn.hidden = !last;
  // Saving goes out only from the last step, where Review is: the go-ahead
  // to replace the cloud setup is a Save, so it goes when the person steps back.
  if (!last) replaceCloudBtn.hidden = true;
  // On the final step the wizard is effectively complete, so leaving means
  // "done" rather than abandoning setup.
  cancelBtn.textContent = last ? "Finish" : "Cancel";
  if (last) renderReview();
  // Refresh provider detection whenever the Local eval step is shown so it
  // reflects any key just saved from the cloud Provider step.
  if (current === stepNamed("local")) loadLocalProviders();
}

// A settings control this caller may not set (mode.refused_fields): its label
// goes, and so does everything onboard.html marks data-goes-with its id.
function hideControl(id) {
  const el = document.getElementById(id);
  if (el) (el.closest("label") || el).classList.add(MODE_OFF);
  document.querySelectorAll(`[data-goes-with="${id}"]`).forEach((c) => c.classList.add(MODE_OFF));
}

// What a hosted board shows (see pageMode). Runs once, when the mode is known;
// a step the person is on that goes is left for the next one shown.
function applyPageMode() {
  if (!hostedPage()) return;
  document.querySelectorAll("[data-local-only]").forEach((el) => el.classList.add(MODE_OFF));
  steps.forEach((s, i) => { if ("localOnly" in s.dataset) skippedSteps.add(i); });
  Object.values(pageMode.refused_fields || {}).forEach(hideControl);
  if (ownerPage()) {
    document.querySelectorAll("[data-hosted]").forEach((el) => { el.textContent = el.dataset.hosted; });
  }
  renderStepper();
  showStep(current);
}

async function loadMode() {
  let caps = {};
  try {
    const resp = await boardFetch("/api/capabilities");
    caps = (resp.ok ? await resp.json() : {}) || {};
    if (caps.mode && typeof caps.mode === "object") pageMode = caps.mode;
  } catch { /* unknown reads as local; the requests below say what failed */ }
  applyPageMode();
  // Said before the steps rather than at the end of them: what this server
  // lacks to save a setup at all, in the sentence its Save is refused with
  // (features.setup). Submit stays enabled, since the gap may close while the
  // page is open, and the server says it again if not.
  const setup = caps.features && caps.features.setup;
  const banner = document.getElementById("setup-banner");
  if (banner && setup && setup.available === false && setup.message) {
    banner.textContent = `⚠ ${setup.message}`;
    banner.hidden = false;
  }
}

// A caller the server refuses the wizard gets its reason and no form, since
// every step would end in that refusal — nor the notices about saving, which
// are no concern of theirs.
function lockWizard(reason) {
  for (const id of ["wizard", "danger-zone", "access-banner", "cloud-setup-banner", "setup-banner"]) {
    document.getElementById(id)?.classList.add(MODE_OFF);
  }
  repoLine.textContent = reason;
}

// "this board" or "this machine": where the page's own server keeps things.
const here = () => (ownerPage() ? "this board" : "this machine");

function showAction(text, kind) {
  actionMsg.textContent = text;
  actionMsg.className = "action-msg" + (kind ? " " + kind : "");
  actionMsg.hidden = false;
}

// Two banners compete for the one slot, written by loaders that race. The
// PUBLIC-repo warning wins and is sticky: onboarding refuses to write secrets to
// a public repo, so burying it under "✓ Editing your existing config" leaves
// nothing on screen to explain the refusal when Save fails. The race was
// theoretical while edit mode meant "has submitted this wizard before"; every
// configured copy enters it now (#145).
let publicRepoWarned = false;

function showBanner(text, kind) {
  if (publicRepoWarned && kind !== "warn") return;
  if (kind === "warn") publicRepoWarned = true;
  statusBanner.textContent = text;
  statusBanner.classList.toggle("ok-banner", kind === "ok");
  statusBanner.hidden = false;
}

// The two Provider-step checkboxes that write a repository VARIABLE, serialized
// as an explicit "yes"/"no" and restored by .checked rather than .value: an
// unchecked box is simply absent from FormData, which the server would read as
// "the form never mentioned it" and leave the variable as it is — so unticking
// either in edit mode would silently do nothing. Both default ON, so "no" is
// the answer that has to survive the trip.
const VARIABLE_TOGGLES = ["gemini_free_tier", "auto_update_weekly"];

// ── Gemini free-tier limits ──────────────────────────────────────────────────
// The checkbox and the three AI Studio boxes live on the Provider step, beside
// the model they describe, and one read of them feeds three writers: the
// repository variables GEMINI_FREE_TIER / GEMINI_LIMITS_JSON (the wizard's
// submit), and .env + config/gemini-limits.json (the local-config save as the
// user leaves that step). Reading them in one place is what keeps the cloud and
// the local run conforming to the same numbers.

// Is the opt-in on AND applicable? The row is hidden for an explicit non-Gemini
// provider, where the flag would be a no-op, and a hidden box must not be read
// as an answer.
function geminiFreeTierOn() {
  const row = document.getElementById("gemini-free-tier-row");
  const cb = form.querySelector('input[name="gemini_free_tier"]');
  return !!(cb && cb.checked && row && !row.hidden);
}

// The model the boxes describe: whatever is in the cloud model field, else what
// a blank field resolves to. Chains are edited one model at a time (lead only).
function geminiLimitsModel() {
  const field = form.querySelector('[name="batch_model"]');
  return leadModel((field && field.value) || geminiFreeTierPick || geminiDefaultModel);
}

// {} = nothing to say; {limits} = a payload to send; {error} = a half-filled row.
// RPM and RPD are the pair pacing and the daily cap need, so one without the
// other is an error the user can see rather than a silent drop. A blank TPM
// OMITS the key: sending null would read as "unlimited" and merge over the
// built-in number, turning the token budget off through the only UI it has.
function readGeminiLimits() {
  if (!geminiFreeTierOn()) return {};
  const model = geminiLimitsModel();
  if (!model) return {};
  const num = (id) => {
    const raw = document.getElementById(id)?.value.trim();
    return raw === "" || raw === undefined ? null : Number(raw);
  };
  const rpm = num("gemini-rpm"), tpm = num("gemini-tpm"), rpd = num("gemini-rpd");
  if (rpm === null && tpm === null && rpd === null) {
    return { limits: { [model]: null } };   // cleared → back to the built-in table
  }
  if (rpm === null || rpd === null) {
    return { error: "Enter both RPM and RPD (TPM may be blank to keep the built-in value)." };
  }
  const row = { rpm, rpd };
  if (tpm !== null) row.tpm = tpm;
  return { limits: { [model]: row } };
}

// Collect the form into a plain object (sites -> array of checked values).
function collectForm() {
  const fd = new FormData(form);
  const obj = {};
  for (const [k, v] of fd.entries()) {
    if (k === "sites") continue; // handled below
    obj[k] = typeof v === "string" ? v : undefined;
  }
  obj.sites = [...form.querySelectorAll('input[name="sites"]:checked')].map((c) => c.value);
  obj.include_easy_apply = form.querySelector('input[name="include_easy_apply"]').checked;
  obj.career_ops_map = form.querySelector('input[name="career_ops_map"]').checked;
  for (const name of VARIABLE_TOGGLES) {
    const cb = form.querySelector(`input[name="${name}"]`);
    if (cb) obj[name] = cb.checked ? "yes" : "no";
  }
  // The AI Studio numbers ride with the submit so the cloud's GEMINI_LIMITS_JSON
  // and the local override file are written from one set of boxes.
  const limits = readGeminiLimits();
  if (limits.limits) obj.gemini_limits = limits.limits;
  return obj;
}

// Is the API key still required? Optional once one is on the repo — but when we
// couldn't read the repo's secrets at all, fall back to the old rule (a
// configured copy keeps whatever it has) rather than force a re-paste over a
// question we were unable to ask.
function apiKeyRequired() {
  return providerKeyOnFile === null ? !editMode : !providerKeyOnFile;
}

// Placeholder + review copy follow whichever of the two answers is in effect.
// Called from both loaders, so it doesn't matter which resolves first.
function refreshApiKeyHint() {
  const el = form.querySelector('input[name="api_key"]');
  if (el) {
    el.placeholder = apiKeyRequired()
      ? "paste your key"
      : "leave blank to keep your saved key";
  }
  showBoardKey();
}

// Name what Save would drop, beside the fields that would do the dropping.
function showSearchDetailWarning(items) {
  searchDetailAtRisk = items;
  const el = document.getElementById("search-detail-warning");
  if (!el || !items.length) return;
  el.hidden = false;
  // Hosted there is no search.yml the person can edit, so no advice to.
  el.textContent = ownerPage()
    ? "⚠ Your saved search sets things these fields can't hold: " + items.join("; ") +
      ". Saving rewrites your searches from this step, so those would be lost."
    : "⚠ Your config/search.yml sets things these fields can't hold: " +
      items.join("; ") + ". Saving rewrites the search passes from this step, " +
      "so those would be lost — edit search.yml directly to keep them.";
}

function renderReview() {
  const f = collectForm();
  const file = resumeInput.files[0];
  // Hoisted: the alignment padding in the template strings below is load-bearing
  // (the review renders as monospace textContent), so branching logic doesn't
  // belong interleaved with it.
  const resumeLabel = file ? file.name
    : resumeOnFile ? "(keeping the one on file)" : "(none selected!)";
  const keyLabel = f.api_key
    ? "•".repeat(Math.min(12, f.api_key.length)) + " (will be written)"
    : apiKeyRequired() ? "(none — required)" : "(keeping your saved key)";
  // The Provider step's free-tier answer and the digest channels are the two
  // things a user can leave configured without seeing them again, so Review is
  // where they are restated — a webhook typed into a password field and never
  // echoed is otherwise unverifiable before Save.
  const freeTierLabel = f.provider !== "gemini" ? "(n/a — not Gemini)"
    : f.gemini_free_tier === "no" ? "no — full-rate requests"
    : "yes — pace and cap to the free-tier limits";
  const channels = [];
  if (f.digest_discord_webhook) channels.push("Discord (new webhook)");
  if (f.digest_email_to) channels.push(`email → ${f.digest_email_to}`);
  const digestLabel = channels.length ? channels.join(" · ")
    : "(unchanged — whatever this repo already has)";
  // The two Local-step selects have no form name (they save to .env on their
  // own button, never with this page's Save), so Review reads them from the DOM
  // and says which hold a choice that button has not saved.
  const unsaved = unsavedLocal();
  const localLabel = (id, name, shown) => (id in localSaved
    ? shown + (unsaved.includes(name) ? " ⚠ not saved" : "") : "(couldn't read what's saved)");
  const cliSelectEl = document.getElementById("local-cli-select");
  const cliLabel = localLabel("local-cli-select", "agent CLI",
                              cliSelectEl.selectedOptions[0]?.textContent || cliSelectEl.value);
  const policyLabel = localLabel("local-submit-policy", "Submit choice",
                                 localValue("local-submit-policy"));
  const lines = [
    `Resume:        ${resumeLabel}`,
    `Name:          ${f.name || "(default)"}`,
    `Contact:       ${[f.email, f.phone, f.location].filter(Boolean).join(" · ") || "(none)"}`,
    `Links:         ${[f.linkedin, f.github, f.website].filter(Boolean).join(" · ") || "(none)"}`,
    `Work auth:     ${[f.citizenship, f.requires_sponsorship === "yes" && "needs sponsorship", f.work_auth_regions && `auth: ${f.work_auth_regions}`].filter(Boolean).join(" · ") || "(defaults)"}`,
    `Target roles:  ${f.target_roles || "(default: Software Engineer)"}`,
    `Avoid:         ${f.negative_roles || "(none)"}`,
    `Comp:          ${f.comp_target || "$130K-170K"} (min ${f.comp_min || "$110K"})`,
    `Locations:     ${f.locations || "(default: US Remote)"}`,
    `Recency:       ${f.hours_old || 24}h · results ${f.results_wanted || 100} · ${f.distance || 50}mi`,
    `Boards:        ${(f.sites || []).join(", ") || "(default)"}`,
    `Easy Apply:    ${f.include_easy_apply ? "yes" : "no"}`,
    `career-ops Map: ${f.career_ops_map ? "yes" : "no"}`,
    `Provider:      ${f.provider}${f.batch_model ? " · " + f.batch_model : ""}`,
    `API key:       ${keyLabel}`,
    `Free tier:     ${freeTierLabel}`,
    `Daily digest:  ${digestLabel}`,
    `Weekly update: ${f.auto_update_weekly === "no" ? "no" : "yes"}`,
  ];
  // The two Local-step answers, only where that step is shown.
  if (!skippedSteps.has(stepNamed("local"))) {
    lines.push(`Agent CLI:     ${cliLabel}`, `At Submit:     ${policyLabel}`);
    if (unsaved.length) {
      lines.push("", `⚠ Not saved: ${listWords(unsaved)}. This page doesn't save `
                     + 'Local settings: press "← Back", then "Save to .env".');
    }
  }
  // Review is the last screen before Save rewrites `searches:`, so the warning
  // has to be here too — not only on a step the user may never open.
  if (searchDetailAtRisk.length) {
    lines.push("", "⚠ Saving replaces your search passes, dropping: "
                   + searchDetailAtRisk.join("; "));
  }
  reviewEl.textContent = lines.join("\n");
}

// Light per-step validation before advancing.
function validateStep(i) {
  // A resume is required only when there isn't one already — asked of the disk,
  // not of whether this wizard has been submitted before.
  if (i === stepNamed("resume") && !resumeInput.files[0] && !resumeOnFile) {
    showAction("Please choose a resume (Markdown, DOCX, ODT, or PDF) to continue.", "error");
    return false;
  }
  actionMsg.hidden = true;
  return true;
}

// Prefill from what this copy is configured with (the server merges the wizard's
// sidecar under the real config files). Scalar inputs / selects: set .value.
// sites: tick matching checkboxes, untick the rest. include_easy_apply: .checked.
//
// The two group fields are applied only when the payload carries them. The
// source used to be a whole form submit, which always did; a prefill assembled
// from the files may cover profile.yml's half and not search.yml's, and
// "absent" must leave the HTML defaults (both boards ticked) rather than clear
// every board.
function prefillForm(saved) {
  for (const [k, v] of Object.entries(saved)) {
    if (k === "sites" || k === "include_easy_apply" || k === "career_ops_map") continue;
    if (VARIABLE_TOGGLES.includes(k)) continue;
    // A repository variable already answered this one — see cloudVariableFields.
    if (cloudVariableFields.has(k)) continue;
    if (v === undefined || v === null || v === "") continue;
    const el = form.querySelector(`[name="${k}"]`);
    if (el && el.tagName !== "FIELDSET") el.value = v;
  }
  if (Array.isArray(saved.sites)) {
    form.querySelectorAll('input[name="sites"]').forEach((cb) => {
      cb.checked = saved.sites.includes(cb.value);
    });
  }
  const easyCb = form.querySelector('input[name="include_easy_apply"]');
  if (easyCb && "include_easy_apply" in saved) easyCb.checked = !!saved.include_easy_apply;
  const mapCb = form.querySelector('input[name="career_ops_map"]');
  if (mapCb && "career_ops_map" in saved) mapCb.checked = saved.career_ops_map === true;
  // Both default ON in the markup, so an absent answer keeps that default —
  // only an explicit "no" from a previous submit unticks them.
  VARIABLE_TOGGLES.forEach((name) => {
    if (cloudVariableFields.has(name)) return;   // the cloud's own answer wins
    const cb = form.querySelector(`input[name="${name}"]`);
    if (cb && name in saved) cb.checked = saved[name] === "yes";
  });
}

// A resume is already on disk: drop `required`, swap the hint, and let step 0
// be walked past. Separate from edit mode because the disk answers it — the
// wizard's own history doesn't.
function allowExistingResume() {
  resumeOnFile = true;
  resumeInput.removeAttribute("required");
  const resumeHint = document.getElementById("resume-hint");
  if (resumeHint) {
    resumeHint.textContent =
      "Resume already on file. Upload a new Markdown, DOCX, ODT, or PDF resume to replace it, or skip this step to keep the existing one.";
  }
}

function enterEditMode() {
  editMode = true;
  // Submit button copy: "Save changes" reads better than "Write secrets"
  // for an edit, and signals this isn't a full re-onboarding.
  submitBtn.textContent = "Save changes";
}

// Leaving the cloud Provider step saves its answers to this server's .env
// (/api/onboard/local-config) first, awaited so loadLocalProviders() on the
// Local step sees the key as configured, and so what the server answers is
// shown: on a hosted board, that the board keeps the key whoever runs it set,
// or keeps its provider for want of a key (`warning`). Answers whether to move
// on: not after a refusal (400: the answer needs fixing here) or a request
// that never arrived, and not the FIRST time the board could not take the
// provider, since that sentence asks for the key on this step — Next again
// goes on. Any other failure is said and passed: the Save does not need it.
let providerSkipSaidFor = null;

async function saveProviderStep() {
  const cloudProvider = form.querySelector('[name="provider"]')?.value;
  const cloudModel    = form.querySelector('[name="batch_model"]')?.value;
  const apiKey        = form.querySelector('[name="api_key"]')?.value?.trim();
  const hasKey        = !!apiKey || !apiKeyRequired();
  const limits        = readGeminiLimits();
  if (limits.error) { showAction(limits.error, "error"); return false; }
  if (!(cloudProvider && hasKey)) return true;
  const body = {
    batch_provider: cloudProvider,
    batch_model:    cloudModel || "",
    batch_cli:      "",
    api_key:        apiKey || "",
    keep_this_machine: true,
    gemini_limits:  limits.limits,
    // handoff_submit_policy is deliberately absent: only the screen that
    // SHOWS a field may write it, and this step's select is still on its
    // static first option until loadLocalProviders() resolves.
  };
  // The free-tier answers belong to THIS step, so this is where they reach
  // .env and config/gemini-limits.json — the same values the submit writes
  // as repository variables, so a local run and the cloud daily conform to
  // one set of numbers. Sent ONLY while the row is visible: hidden for a
  // non-Gemini CLOUD provider, the checkbox is not an answer, and an
  // explicit `false` would clear GEMINI_FREE_TIER for a user whose cloud
  // runs on OpenAI while their local eval and tailoring run on a free
  // Gemini key — with no control left anywhere to turn it back on.
  // Omitting the field is the "didn't mention it, don't touch it" case
  // LocalConfigRequest.gemini_free_tier is `bool | None` for.
  const ftRow = document.getElementById("gemini-free-tier-row");
  if (ftRow && !ftRow.hidden) body.gemini_free_tier = geminiFreeTierOn();
  let resp, answer;
  try {
    resp = await boardFetch("/api/onboard/local-config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    answer = await resp.json().catch(() => ({}));
  } catch (e) {
    showAction(e.message, "error");
    return false;
  }
  if (!resp.ok) {
    showAction(typeof answer.detail === "string" && answer.detail ? answer.detail
      : `Couldn't save these settings on ${here()} (error ${resp.status}).`, "error");
    return resp.status !== 400;
  }
  if (answer.warning) showAction(answer.warning, "warn");
  const skipped = Array.isArray(answer.skipped) && answer.skipped.length > 0;
  if (skipped && providerSkipSaidFor !== cloudProvider) {
    providerSkipSaidFor = cloudProvider;
    return false;
  }
  return true;
}

async function goNext() {
  if (!validateStep(current)) return;
  if (current === stepNamed("provider")) {
    nextBtn.disabled = true;     // one save at a time
    const go = await saveProviderStep().finally(() => { nextBtn.disabled = false; });
    if (!go) return;
  }
  showStep(stepAfter(current, 1));
}
nextBtn.addEventListener("click", goNext);
backBtn.addEventListener("click", () => showStep(stepAfter(current, -1)));

// When a resume is chosen, parse it and autofill the About fields. Only fills
// fields the user hasn't already typed into, so it never clobbers manual edits.
const ABOUT_FIELDS = ["name", "email", "phone", "location", "linkedin", "github", "website"];
const autofillNote = document.getElementById("about-autofill-note");

// Why an upload was refused: the server's own sentence, else the size one (a
// proxy refuses a body past its own limit with an HTML page), else the status.
function uploadRefusal(resp, body, limit, advice) {
  if (typeof body.detail === "string" && body.detail) return body.detail;
  if (resp.status === 413) return `That file is over ${megabytes(limit)} MB — ${advice}.`;
  return `Couldn't read that file just now (error ${resp.status}) — try again.`;
}

resumeInput.addEventListener("change", async () => {
  const file = resumeInput.files[0];
  showCloudSetupNotHere();
  if (!file) return;
  // Checked before anything is sent, in the server's words. The input is
  // cleared, so the Save cannot carry it either.
  if (file.size > uploadMaxBytes.resume) {
    resumeInput.value = "";
    showCloudSetupNotHere();
    showAction(`That file is over ${megabytes(uploadMaxBytes.resume)} MB — upload a smaller résumé.`,
               "error");
    return;
  }
  showAction("Reading your resume…", "");
  try {
    // The body is the file itself and the name says its format, as for the
    // guidance import: the server refuses it at the cap as it arrives.
    const resp = await boardFetch(
      `/api/onboard/parse-resume?filename=${encodeURIComponent(file.name)}`,
      { method: "POST", body: file });
    const info = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(uploadRefusal(resp, info, uploadMaxBytes.resume, "upload a smaller résumé"));
    }
    let filled = 0;
    for (const k of ABOUT_FIELDS) {
      const el = form.querySelector(`[name="${k}"]`);
      if (el && info[k] && !el.value) { el.value = info[k]; filled++; }
    }
    if (autofillNote) {
      autofillNote.hidden = false;
      autofillNote.textContent = filled
        ? `Autofilled ${filled} field${filled === 1 ? "" : "s"} from your resume — review them in step 2 (About).`
        : "Couldn't auto-detect contact details; fill them in step 2 (About).";
    }
    showAction(
      filled ? `Resume loaded — autofilled ${filled} About field${filled === 1 ? "" : "s"}.` : "Resume loaded.",
      "ok"
    );
  } catch (e) {
    showAction(String(e.message || e), "error");
  }
});

// "Import from file" for the tailoring guidance: the server extracts the text
// (and caps it), and it lands in the textarea — never straight on disk — so the
// person reads and edits exactly what every tailoring prompt will be given
// before Save writes it. The body is the file itself; the name says its format.
const guidanceBox = form.querySelector('[name="tailoring_instructions"]');
const guidanceImport = document.getElementById("tailoring-import");
document.getElementById("tailoring-import-btn").addEventListener("click", () => guidanceImport.click());
guidanceImport.addEventListener("change", async () => {
  const file = guidanceImport.files[0];
  guidanceImport.value = "";            // choosing the same file again re-imports it
  if (!file) return;
  const advice = "import a smaller document, or paste the guidance in";
  if (file.size > uploadMaxBytes.guidance) {
    showAction(`That file is over ${megabytes(uploadMaxBytes.guidance)} MB — ${advice}.`, "error");
    return;
  }
  if (guidanceBox.value.trim() &&
      !confirm(`Replace the tailoring instructions in the box with the text of ${file.name}?`)) return;
  showAction(`Reading ${file.name}…`, "");
  try {
    const resp = await boardFetch(
      `/api/onboard/extract-text?filename=${encodeURIComponent(file.name)}`,
      { method: "POST", body: file });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(uploadRefusal(resp, body, uploadMaxBytes.guidance, advice));
    guidanceBox.value = body.text;
    showAction(
      body.truncated
        ? `Imported the first ${body.text.length.toLocaleString()} of ${body.chars.toLocaleString()} ` +
          `characters of ${file.name} — the limit is ${body.limit.toLocaleString()}. ` +
          "Review and trim it in the box, then Save."
        : `Imported ${file.name} into the tailoring instructions — review it in the box, then Save.`,
      body.truncated ? "error" : "ok");
  } catch (e) {
    showAction(String(e.message || e), "error");
  }
});

// Why a Save was refused: the server's own sentence when it sent one. A proxy's
// refusal is an HTML page, and the one an upload invites is 413.
function saveRefusal(resp, body) {
  if (typeof body.detail === "string" && body.detail) return body.detail;
  if (resp.status === 413) {
    return `That résumé is over ${megabytes(uploadMaxBytes.resume)} MB — upload a smaller one.`;
  }
  if (hostedPage()) {
    return `The board couldn't save this just now (error ${resp.status}) — try again in a minute, `
      + "and if it keeps happening, ask whoever runs this server.";
  }
  return `onboarding failed (${resp.status})`;
}

// The Save. `replaceCloud` is the person's go-ahead, given with the button the
// server's cloud-overwrite refusal (409 with `cloud_setup`) brings up, to
// replace a setup their copy has on GitHub and this server lacks; sent only on
// that resend and never saved (the server drops it from the sidecar).
async function saveSetup(replaceCloud) {
  const f = collectForm();
  // Each field is optional exactly when the thing it supplies already exists —
  // a resume on disk (the server extracts it), a provider secret on the repo.
  if (!resumeOnFile && !resumeInput.files[0]) {
    showAction("A resume is required (Markdown, DOCX, ODT, or PDF).", "error");
    showStep(stepNamed("resume"));
    return;
  }
  if (apiKeyRequired() && !f.api_key) {
    // Hosted, the person has no key of their own until they get one, and the
    // copy's cloud run cannot evaluate without one.
    showAction(ownerPage()
      ? "An API key is required so your daily cloud run can evaluate jobs. Gemini's is free "
        + "(get one at aistudio.google.com), or ask whoever runs this server to share theirs."
      : "An API key is required to evaluate jobs.", "error");
    showStep(stepNamed("provider"));
    return;
  }
  const limitsCheck = readGeminiLimits();
  if (limitsCheck.error) { showAction(limitsCheck.error, "error"); showStep(stepNamed("provider")); return; }
  if (replaceCloud) f.replace_cloud_setup = true;

  const fd = new FormData();
  // Only attach the resume when one is actually selected. The server treats
  // the missing field as "keep the existing resume on disk."
  if (resumeInput.files[0]) fd.append("resume", resumeInput.files[0]);
  fd.append("form", JSON.stringify(f));

  submitBtn.disabled = true;
  replaceCloudBtn.hidden = true;
  showAction(ownerPage()
    ? "Saving your setup on this board and on GitHub… this can take a few minutes."
    : "Generating your profile and writing secrets… this can take a few minutes.", "");
  let resp = null;
  let body = {};
  try {
    resp = await fetch("/api/onboard", { method: "POST", body: fd });
    body = await resp.json().catch(() => ({}));
  } catch { /* no answer: below */ }
  submitBtn.disabled = false;
  // The Save runs to its end whether or not anyone waits for it, so a gateway
  // that gave up (504) or an answer that never came may still be finishing. A
  // redirect is the sign-in proxy turning the request away before the board
  // saw it. Behind that proxy an expired session's redirect goes on to
  // GitHub, which fetch cannot follow, so it throws just as a dropped answer
  // does: hosted, a board that answers nothing now either is read as signed
  // out. The status is read again either way, and says what it can.
  if (!resp || resp.redirected || resp.status === 504) {
    let said;
    if (resp && resp.redirected) said = `${SIGNED_OUT} Nothing was saved.`;
    else if (!resp && hostedPage() && !(await boardAnswers())) {
      said = `${SIGNED_OUT} Your changes may not have been saved — sign in again and check them.`;
    } else if (resp || hostedPage()) said = "This may still be finishing — reload this page in a minute.";
    else said = "Lost contact with the server while saving — check that it's still running, then reload this page.";
    showAction(said, "error");
    loadStatus();
    return;
  }
  if (resp.status === 409 && Array.isArray(body.cloud_setup) && body.cloud_setup.length) {
    showAction(saveRefusal(resp, body), "error");
    replaceCloudBtn.hidden = false;
    return;
  }
  if (!resp.ok) {
    showAction(saveRefusal(resp, body), "error");
    return;
  }
  // A Save that worked can still carry something the person must act on —
  // a Markdown resume whose upload PDF could not be rendered — so it is
  // shown with the success line rather than lost in the server log.
  const warnings = (body.warnings || []).join(" ");
  const written = body.secrets_written || [];
  const repo = body.repo || "your GitHub copy";
  // Hosted, nothing about secret names. Both are sent to the board's own
  // ▶ Run now rather than given a second one here: it is the one that says
  // what a run costs and what is in its way before it starts anything.
  showAction(
    (ownerPage()
      ? `Done — your setup is saved on this board and in ${repo}, and your daily cloud run `
        + 'uses it from its next run. To search today, go back to your board and click "Run now".'
      : `Done — wrote ${written.length} secrets to ${repo}: ${written.join(", ")}. `
        + 'You can now go back and click "Run now".')
    + (warnings ? ` Note: ${warnings}` : ""),
    warnings ? "error" : "ok"
  );
  submitBtn.hidden = true;
  nextBtn.hidden = true;
  cloudSetupNotHere = [];
  showCloudSetupNotHere();
}

// Enter in a field submits the form from whichever step is showing: the
// Save button, hidden until the last step, is still the form's default
// button. Only the last step saves. Anywhere else Enter is Next, so the
// Provider step's own save (the key the board keeps) still runs and Review
// is not skipped.
function onWizardSubmit(e) {
  e.preventDefault();
  if (stepAfter(current, 1) !== current) {
    if (!nextBtn.disabled) nextBtn.click();
    return;
  }
  saveSetup(false);
}
form.addEventListener("submit", onWizardSubmit);
replaceCloudBtn.addEventListener("click", () => saveSetup(true));

// Which digest channels the repo already has, by secret. Secrets are
// write-only, so this is the only way an edit-mode visit can say "you already
// have this" — without it the blank webhook field reads as "not set up" and the
// user pastes it again every visit.
function showDigestStatus(s) {
  const el = document.getElementById("digest-status");
  if (!el) return;
  // Unknown when the secrets could not be read (null): saying "none yet" then
  // would invite pasting a webhook the repo already has.
  if (s.secrets_readable === false) { el.hidden = true; return; }
  const have = [];
  if (s.has_digest_discord) have.push("Discord");
  if (s.has_digest_email) have.push("email");
  el.hidden = false;
  el.textContent = have.length
    ? `${have.join(" + ")} digest: configured — leave the fields blank to keep it.`
    : "No digest configured yet — either channel below is enough.";
}

// Repository VARIABLES are readable, so edit mode prefills the digest
// thresholds and the two checkboxes from what the cloud actually runs on.
// Once, from loadStatus: the fields are user-editable and re-applying them
// later would undo typing. Absent names leave the markup defaults alone,
// which is what makes "checked unless you said otherwise" hold.
let cloudVariablesApplied = false;
// Which of those fields a variable actually filled. Four fields can be written
// by BOTH loaders, and the documented precedence is that what the repository
// holds wins over the sidecar of the last submit — the files/variables are what
// the pipeline acts on. That used to be settled by whichever fetch resolved
// last (status shells out to gh; prefill reads files), i.e. by timing rather
// than by a rule, and a cached or stubbed gh flipped it. prefillForm skips
// every name in here, so the sidecar fills a field only when /api/onboard/status
// returned no variable for it — and if the status call fails outright the set
// stays empty and the sidecar fills everything, which is the right degradation.
const cloudVariableFields = new Set();
function prefillCloudVariables(vars) {
  if (cloudVariablesApplied) return;
  cloudVariablesApplied = true;
  const put = (field, name) => {
    const el = form.querySelector(`[name="${field}"]`);
    if (el && vars[name] !== undefined && vars[name] !== "") {
      el.value = vars[name];
      cloudVariableFields.add(field);
    }
  };
  put("digest_min_score", "DIGEST_MIN_SCORE");
  put("digest_limit", "DIGEST_LIMIT");
  const tick = (field, name, on) => {
    const cb = form.querySelector(`input[name="${field}"]`);
    if (cb && vars[name] !== undefined) {
      cb.checked = on(vars[name]);
      cloudVariableFields.add(field);
    }
  };
  // update-from-template.yml's schedule proceeds only on the exact string
  // "true", so that is the only value that reads as checked.
  tick("auto_update_weekly", "AUTO_UPDATE_FROM_TEMPLATE", (v) => v === "true");
  tick("gemini_free_tier", "GEMINI_FREE_TIER", (v) => v === "true");
}

// What GitHub would not let the server read: the token's problem, in the
// server's own sentence (gh.access_problem; hosted, it says who to ask). The
// page still uses whatever was readable.
function showAccessProblem(s) {
  const el = document.getElementById("access-banner");
  if (!el || !s.token_problem) return;
  const what = s.secrets_readable === false ? "secrets" : "variables";
  el.textContent = ownerPage() ? `⚠ ${s.token_problem}`
    : `⚠ Couldn't read this repo's ${what}: ${s.token_problem}`;
  el.hidden = false;
}

// What a Save from here would replace in the copy's cloud setup (the server's
// onboard.cloud_setup_at_risk), said before the steps, since the Save stops
// and asks first. A résumé chosen on step 0 supplies the résumé, so the list
// is said again whenever one is chosen.
let cloudSetupNotHere = [];

function showCloudSetupNotHere() {
  const el = document.getElementById("cloud-setup-banner");
  if (!el) return;
  const items = cloudSetupNotHere.filter(
    (x) => !(x.secret === "RESUME_TXT_B64" && resumeInput.files[0]));
  el.hidden = !items.length;
  if (!items.length) return;
  const them = items.length === 1 ? "it" : "them";
  el.textContent =
    `⚠ Your copy already has ${listWords(items.map((x) => x.what))} saved on GitHub, and `
    + `${here()} doesn't have ${them}. Saving here would replace ${them} with what you enter `
    + "in these steps, so you'll be asked to confirm first."
    + (ownerPage() ? " If your setup is on a computer of yours, whoever runs this server can "
      + "copy it onto this board for you instead." : "");
}

// Load repo status up front so the user knows where secrets will go (and whether
// the repo is private). Answers false when the server refuses this caller the
// wizard (403): the page is then locked with the server's reason, and nothing
// else is asked.
async function loadStatus() {
  let resp, s;
  try {
    resp = await boardFetch("/api/onboard/status");
    s = await resp.json().catch(() => ({}));
  } catch (err) {
    repoLine.textContent = err.message;
    return true;
  }
  if (resp.status === 403) {
    lockWizard(typeof s.detail === "string" && s.detail ? s.detail
      : "Setup can't be changed from here.");
    return false;
  }
  if (!resp.ok) {
    // Hosted, the server's detail is already a sentence saying who can help.
    repoLine.textContent = ownerPage()
      ? (typeof s.detail === "string" && s.detail) || "This board couldn't read your GitHub "
        + "copy just now — reload this page in a minute, and if it keeps happening, ask whoever "
        + "runs this server."
      : `Could not read repo status: ${s.detail || resp.status}. Is gh installed and authenticated?`;
    return true;
  }
  repoLine.textContent = ownerPage() ? `Your GitHub copy: ${s.repo} (${s.visibility})`
    : `Target repo: ${s.repo} (${s.visibility})`;
  reviewRepo.textContent = s.repo;
  // null when the secrets could not be read: unknown, which apiKeyRequired
  // answers by the older rule rather than demand a key that may be there.
  providerKeyOnFile = typeof s.has_provider === "boolean" ? s.has_provider : null;
  refreshApiKeyHint();
  showDigestStatus(s);
  prefillCloudVariables(s.variables || {});
  showAccessProblem(s);
  cloudSetupNotHere = Array.isArray(s.cloud_setup_not_here) ? s.cloud_setup_not_here : [];
  showCloudSetupNotHere();
  if (s.visibility === "PUBLIC") {
    showBanner(
      "⚠ This repo is PUBLIC. Make your fork private before onboarding — " +
      "onboarding will refuse to write secrets to a public repo.", "warn");
  }
  // Note: the "already configured" banner is set inside loadSavedConfig
  // (it knows whether we entered edit mode) so we don't double up here.
  return true;
}

// If this copy is already configured, prefill every form field from what it is
// configured WITH so the user only has to touch the knob they want to change.
// The API key is never prefilled (it lives in GitHub Secrets, write-only).
//
// The reset panel shows only when the server says there are results to wipe.
// A read that failed reveals nothing: it used to fail OPEN, which on a board
// whose server refused the read put a reset on screen that the same server
// refuses too, and anywhere else guessed at a destructive control. A local
// copy whose read fails has that to fix first, and the panel is back once it
// answers. A hosted board never shows it (data-local-only).
function revealDangerZone(hasState) {
  const danger = document.getElementById("danger-zone");
  if (danger && hasState === true) danger.hidden = false;
}

async function loadSavedConfig() {
  try {
    const resp = await boardFetch("/api/onboard/load-config");
    if (!resp.ok) return;
    const { form: saved, configured, has_resume, has_state,
            search_detail_at_risk, upload_max_bytes } = await resp.json();
    for (const k of Object.keys(uploadMaxBytes)) {
      const n = (upload_max_bytes || {})[k];
      if (Number.isFinite(n) && n > 0) uploadMaxBytes[k] = n;
    }

    // Gate the reset panel on has_state — job-search RESULTS exist — not on
    // setup. `saved` misses a CLI-set-up copy, and `has_resume` both
    // false-reveals (a hand-dropped resume before the first run: nothing to
    // reset, which is the exposure this gate exists to prevent) and
    // false-hides (`run-ui.sh --data` against an extracted artifact: a full
    // tracker with no local resume).
    revealDangerZone(has_state);

    // Each of these answers its own question, so each is applied on its own
    // terms — a resume with no config still opens step 0, and a config with no
    // resume still prefills. Nothing configured means nothing to prefill: the
    // server sends form: null there (config/search.yml is the example until the
    // user answers), and the early return keeps the banner off too.
    if (has_resume) allowExistingResume();
    if (!configured) return;
    if (saved) prefillForm(saved);
    showSearchDetailWarning(search_detail_at_risk || []);
    enterEditMode();
    refreshApiKeyHint();
    // The banner is a CLAIM about the fields, so it has to match them. This copy
    // is set up, but if nothing could be read back — an unparseable profile.yml,
    // say — the form is blank, and "the fields show what's in effect now" over a
    // blank form is the #145 screenshot with a banner denying it.
    showBanner(saved
      ? "✓ Editing your existing config — the fields show what's in effect now. " +
        "Change what you need and click Save changes; leave resume / API key " +
        "blank to keep them as they are."
      : "✓ This copy is already set up, but none of its settings could be read " +
        "back — " + (ownerPage() ? "ask whoever runs this server if that's unexpected"
          : "check config/search.yml and career-ops/config/profile.yml") + ". The " +
        "fields below are blank and will be saved as shown.", "ok");
  } catch { /* nothing to prefill; the status line says whether the board answers */ }
}

// ── Which key the board uses (hosted) ───────────────────────────────────────
// /api/onboard/providers, kept for the hint below: per provider, whether the
// board has a key (`configured`) and, for a board's owner, whether it is the
// one whoever runs the server set (`admin_key`) — which stays in charge on the
// board (save_local_config keeps it), so a key typed here reaches the cloud
// run but not the board.
let boardProviders = [];

// A provider as the Provider step's select names it ("Gemini", not "gemini").
function providerLabel(name) {
  const opt = form.querySelector(`select[name="provider"] option[value="${name}"]`);
  return opt ? opt.textContent.split(" (")[0] : name;
}

function showBoardKey() {
  const el = document.getElementById("board-key-hint");
  if (!el || !ownerPage()) return;
  const name = form.querySelector('[name="provider"]')?.value || "";
  const p = boardProviders.find((x) => x.name === name);
  el.hidden = !p;
  if (!p) return;
  const label = providerLabel(name);
  // The board having a key says nothing about the copy's GitHub: leaving this
  // step writes the key to the board's .env before the Save, so a Save that
  // was refused or abandoned leaves the board keyed and the repo not — and
  // the Save then needs the key again (apiKeyRequired).
  const repoHasNone = providerKeyOnFile === false;
  el.textContent = p.admin_key
    ? `This board uses the ${label} key whoever runs this server set, and keeps using it. `
      + (repoHasNone
        ? "Your copy's GitHub has no AI key yet, so type yours here for its daily cloud run."
        : "A key you type here is saved for your copy's daily cloud run.")
    : p.configured && repoHasNone
      ? `This board has your ${label} key, but your copy's GitHub doesn't have one yet — `
        + "type it again here so your daily cloud run can use it."
    : p.configured
      ? `This board already has the ${label} key you saved before. Type a new one only to `
        + "replace it, on this board and in your copy's daily cloud run."
      : `This board has no ${label} key yet, so the one you type here is what the board uses.`
        + (providerKeyOnFile ? " A key you saved to GitHub before can't be read back, so "
          + "type it again to use it here." : "");
}

// ── Local settings — .env (step 6): eval provider, tailoring, handoff folder ──

// The step's controls, under the name Review gives each setting. A provider,
// its model and its key are one setting, since a model belongs to a provider.
const LOCAL_SETTINGS = {
  "evaluation settings": ["local-provider-select", "local-model-input", "local-api-key"],
  "tailoring settings": ["local-tailor-provider", "local-tailor-model", "local-tailor-key"],
  "agent CLI": ["local-cli-select"],
  "Submit choice": ["local-submit-policy"],
  "handoff folder": ["local-handoff-dir"],
};
// What .env holds for each control, as last read or saved here. Empty until the
// first read, and then nothing can be called unsaved.
const localSaved = {};

const localValue = (id) => document.getElementById(id)?.value.trim() || "";

// The settings whose controls differ from what .env holds.
function unsavedLocal() {
  return Object.keys(LOCAL_SETTINGS).filter((name) => LOCAL_SETTINGS[name]
    .some((id) => id in localSaved && localValue(id) !== localSaved[id]));
}

// Fills the step, and wires the Provider step's hints, so it runs at load in every mode.
// A board's owner gets no agent CLIs, submit policies or server paths in the
// payload (their step is skipped), so each of those is read as possibly absent.

async function loadLocalProviders() {
  const detection = document.getElementById("local-provider-detection");
  const select    = document.getElementById("local-provider-select");
  const cliSelect = document.getElementById("local-cli-select");
  const modelInput = document.getElementById("local-model-input");
  const modelHint  = document.getElementById("local-model-hint");
  const cliHint    = document.getElementById("local-cli-hint");
  if (!detection) return;
  try {
    const resp = await boardFetch("/api/onboard/providers");
    const d = await resp.json();
    if (!resp.ok) throw new Error(d.detail || `error ${resp.status}`);
    const cliTools = Array.isArray(d.cli_tools) ? d.cli_tools : [];
    boardProviders = Array.isArray(d.api_providers) ? d.api_providers : [];
    d.current = d.current || {};
    d.provider_defaults = d.provider_defaults || {};

    // This runs again each time the step is shown. A setting changed there and
    // not saved keeps what the person chose; the rest take what .env says now.
    const kept = {};
    for (const id of unsavedLocal().flatMap((name) => LOCAL_SETTINGS[name])) kept[id] = localValue(id);
    const show = (el, saved) => {
      el.value = saved;
      localSaved[el.id] = localValue(el.id);   // read back: a select blanks a name it doesn't list
      if (el.id in kept) el.value = kept[el.id];
    };
    // A saved key is never sent back, so one typed here is unsaved until the button is pressed.
    localSaved["local-api-key"] ??= "";
    localSaved["local-tailor-key"] ??= "";

    // Build detection summary.
    const apiLines = boardProviders.map((p) => {
      const tick = p.configured ? "✓" : "✗";
      const why = p.configured ? "" : ` (${p.missing || "no key"})`;
      return `<span class="${p.configured ? "ok-text" : "muted"}">${tick} ${p.name}${why}</span>`;
    });
    const cliLines = cliTools.map((c) => {
      const tick = c.available ? "✓" : "✗";
      return `<span class="${c.available ? "ok-text" : "muted"}">${tick} ${c.name}</span>`;
    });
    detection.innerHTML =
      `<strong>API providers:</strong> ${apiLines.join(" &nbsp; ")} &nbsp;&nbsp; ` +
      `<strong>CLIs:</strong> ${cliLines.join(" &nbsp; ")}`;

    // One with no key (an agent CLI) says what pays instead.
    const optionName = (p) => (p.note ? `${p.name} — ${p.note}` : p.name);

    // Populate provider select — only configured ones enabled.
    select.innerHTML = '<option value="">— auto-detect (first available key) —</option>';
    for (const p of boardProviders) {
      const opt = document.createElement("option");
      opt.value = p.name;
      opt.textContent = optionName(p) + (p.configured ? " ✓" : ` (${p.missing || "no key"})`);
      if (!p.configured) opt.disabled = true;
      select.appendChild(opt);
    }
    show(select, d.current.batch_provider || "");

    // Current model.
    show(modelInput, d.current.batch_model || "");

    // Tailoring provider/model (optional — blank inherits the eval provider/model).
    // Every provider is selectable (a key can be supplied below), so none disabled.
    const tailorSelect = document.getElementById("local-tailor-provider");
    const tailorModel = document.getElementById("local-tailor-model");
    if (tailorSelect) {
      tailorSelect.innerHTML = '<option value="">— same as evaluation —</option>';
      for (const p of boardProviders) {
        const opt = document.createElement("option");
        opt.value = p.name;
        opt.textContent = optionName(p) + (p.configured ? " ✓" : ` (${p.missing || "needs key"})`);
        tailorSelect.appendChild(opt);
      }
      show(tailorSelect, d.current.tailor_provider || "");
    }
    if (tailorModel) show(tailorModel, d.current.tailor_model || "");

    // A model name is one provider's, and an agent CLI's and an API's never
    // match: choosing across that line leaves the box blank, or back on the
    // saved model when the saved provider is chosen again. `note` marks a CLI.
    const signsIn = (name) => boardProviders.some((p) => p.name === name && p.note);
    const modelFollows = (providerSelect, box, saved, savedModel) => {
      if (!providerSelect || !box) return;
      let was = providerSelect.value;
      providerSelect.onchange = () => {
        const now = providerSelect.value;
        if (signsIn(was) || signsIn(now)) box.value = now === saved ? savedModel : "";
        was = now;
      };
    };
    modelFollows(select, modelInput, d.current.batch_provider || "", d.current.batch_model || "");
    modelFollows(tailorSelect, tailorModel,
                 d.current.tailor_provider || "", d.current.tailor_model || "");

    const handoffDirInput = document.getElementById("local-handoff-dir");
    if (handoffDirInput) show(handoffDirInput, d.current.handoff_out_dir || "");

    // Current Gemini free-tier opt-in.
    const freeTierCb = document.getElementById("gemini-free-tier");
    // Only an explicit "on" in .env is applied. `current.gemini_free_tier` is a
    // bool, so it cannot tell "the key says false" from "there is no key", and
    // the box is checked in the markup on purpose — an unpaced free key 429s on
    // its first busy run. An explicit OFF comes back through the sidecar or the
    // repository variable, both of which do carry the distinction.
    if (freeTierCb && d.current.gemini_free_tier) freeTierCb.checked = true;

    // Rate limits for whichever model is in the box. Re-read on every model
    // change: the numbers are per-model, so fields left showing the previous
    // model's values would be saved against the new one.
    const limitEls = {
      rpm: document.getElementById("gemini-rpm"),
      tpm: document.getElementById("gemini-tpm"),
      rpd: document.getElementById("gemini-rpd"),
    };
    const limitStatus = document.getElementById("gemini-limits-status");
    const cloudProvider = form.querySelector('[name="provider"]');
    const cloudModel    = form.querySelector('[name="batch_model"]');
    const cloudHint     = document.getElementById("cloud-model-hint");
    geminiDefaultModel = d.provider_defaults.gemini || "";
    geminiFreeTierPick = d.free_tier_recommendation || "";

    function showLimits() {
      if (!limitEls.rpm) return;
      // The boxes sit beside the CLOUD model field now, so that field names the
      // model they describe (blank → what a blank field resolves to).
      const m = geminiLimitsModel();
      const mine = (d.current.gemini_limits_user || {})[m];
      const eff = (d.current.gemini_limits || {})[m];
      // VALUES come only from the user's own row; the baked numbers are shown as
      // PLACEHOLDERS. Prefilling them as values made "just press Save" write a
      // frozen copy of the built-in table into the override file — which then
      // shadows every future template update to those numbers, silently, and
      // made onboard.html's "leave all three blank" instruction unreachable.
      // Only when the model they describe changed: loadLocalProviders re-runs
      // every time the Local step is opened, and re-seeding here would wipe
      // numbers the user typed on the Provider step on the way past.
      if (limitsShownModel !== m) {
        limitsShownModel = m;
        limitEls.rpm.value = mine?.rpm ?? "";
        limitEls.tpm.value = mine?.tpm ?? "";
        limitEls.rpd.value = mine?.rpd ?? "";
      }
      limitEls.rpm.placeholder = eff?.rpm ?? "e.g. 15";
      limitEls.tpm.placeholder = eff?.tpm ?? "e.g. 250000";
      limitEls.rpd.placeholder = eff?.rpd ?? "e.g. 1000";
      if (!limitStatus) return;
      if (!m) {
        limitStatus.textContent = "Pick a model to set its limits.";
      } else if (mine) {
        limitStatus.textContent = `${m}: using your saved numbers.`;
      } else if (eff) {
        limitStatus.textContent = `${m}: using the built-in fallback — override it below.`;
      } else {
        limitStatus.textContent =
          `${m} has no known limits, so pacing and the daily cap can't apply. Enter them below.`;
      }
      // BATCH_MODEL accepts a comma-separated failover chain whose daily
      // capacity is the SUM across members, but these three fields edit one
      // model. Say so, rather than let a chain user think they've covered it.
      if (isChain(cloudModel && cloudModel.value)) {
        // Hosted, there is no file the person could add the others to.
        limitStatus.textContent += ownerPage()
          ? " (Chain detected — these fields set the first model's limits only.)"
          : " (Chain detected — these fields edit the first model only; add the others"
            + " to config/gemini-limits.json by hand.)";
      }
    }

    // The cloud Provider step owns the free-tier row and the model placeholder.
    // A blank model on Gemini is not the provider default — the server computes
    // the free tier's best row — so the hint has to say which, or the user reads
    // "leave blank for provider default" and gets something else.
    function updateCloudProvider() {
      const pName = cloudProvider ? cloudProvider.value : "";
      const row = document.getElementById("gemini-free-tier-row");
      if (row) row.hidden = pName !== "gemini";
      if (cloudHint) {
        const isGemini = pName === "gemini";
        const rec = geminiFreeTierPick;
        cloudHint.hidden = !(isGemini && rec);
        // Hosted, a blank Gemini model is the same pick on the board too
        // (save_local_config), not the provider default's 20 requests a day.
        cloudHint.textContent = isGemini && rec
          ? `Blank = ${rec} on Gemini's free tier (the fastest model whose limits cover a normal day's jobs)`
            + (ownerPage() ? ", on this board and in the cloud" : "") + "; "
            + "other providers use their own default. The cloud's provider and model are "
            + "rewritten only when you paste a key above — leave it blank to keep the saved "
            + "key and they stay as they are."
          : "";
      }
      showLimits();
      showBoardKey();
    }
    if (cloudProvider) cloudProvider.addEventListener("change", updateCloudProvider);
    if (cloudModel) cloudModel.addEventListener("input", showLimits);
    updateCloudProvider();

    // Update the LOCAL model hint when the local provider changes.
    function updateModelHint() {
      const pName = select.value;
      const def = d.provider_defaults[pName] || "";
      modelHint.hidden = !def;
      modelHint.textContent = def ? `Default for ${pName}: ${def}` : "";
    }
    select.addEventListener("change", updateModelHint);
    updateModelHint();

    // The CLI select is RENDERED from the registry (id, label, tier, installed)
    // rather than relabelled in place: the tier is what the choice turns on, and
    // free-first order is the registry's, not the markup's. The static options
    // in onboard.html stay as the no-JS fallback and as the drift guard's
    // subject (tests/test_app_onboard.py::TestOnboardHtmlAgentClis).
    if (cliTools.length) {
      cliSelect.innerHTML = "";
      for (const c of cliTools) {
        const opt = document.createElement("option");
        opt.value = c.id || c.name;
        // `batch_note`: set on a CLI career-ops' batch runner can't run (#187).
        opt.textContent = `${c.label || opt.value} — ${c.tier || "?"}`
          + (c.batch_note ? `, ${c.batch_note}` : "")
          + (c.installed ? " ✓ installed" : " (not installed)");
        cliSelect.appendChild(opt);
      }
    }
    show(cliSelect, d.current.batch_cli
      || (cliTools.find((c) => c.default) || {}).id
      || cliSelect.value);

    // The hint is the registry's own tier note, verbatim — it is where the free
    // tier's real cost lives (daily/weekly quota, data use) — plus the install
    // line when the CLI isn't on PATH.
    function updateCliHint() {
      const found = cliTools.find((c) => (c.id || c.name) === cliSelect.value);
      if (!found) { cliHint.textContent = ""; return; }
      const parts = [];
      if (found.tier_note) parts.push(found.tier_note);
      if (!found.installed && found.install_hint) {
        parts.push(`Not on PATH — install it: ${found.install_hint}`);
      }
      cliHint.textContent = parts.join(" ");
    }
    cliSelect.addEventListener("change", updateCliHint);
    updateCliHint();

    // Submit policy: options and glosses are the server's copy of
    // handoff.SUBMIT_POLICIES, so the wizard can't offer a policy a run would
    // reject. The static options stay as the no-JS fallback and the guard's
    // subject (TestOnboardHtmlSubmitPolicy).
    const policySelect = document.getElementById("local-submit-policy");
    const policyHint   = document.getElementById("local-submit-policy-hint");
    if (policySelect && Array.isArray(d.submit_policies) && d.submit_policies.length) {
      const chosen = d.current.handoff_submit_policy
        || (d.submit_policies.find((p) => p.default) || {}).id || "";
      policySelect.innerHTML = "";
      for (const p of d.submit_policies) {
        const opt = document.createElement("option");
        opt.value = p.id;
        opt.textContent = p.id + (p.default ? " (default)" : "");
        policySelect.appendChild(opt);
      }
      show(policySelect, chosen || policySelect.value);
      const showPolicy = () => {
        const found = d.submit_policies.find((p) => p.id === policySelect.value);
        if (policyHint) policyHint.textContent = found ? found.gloss : "";
      };
      policySelect.addEventListener("change", showPolicy);
      showPolicy();
    }
  } catch (e) {
    detection.textContent = "Could not detect providers: " + (e.message || e);
  }
}

document.getElementById("save-local-btn")?.addEventListener("click", async () => {
  const btn     = document.getElementById("save-local-btn");
  const msgEl   = document.getElementById("local-save-msg");
  const provider = document.getElementById("local-provider-select").value;
  const model    = document.getElementById("local-model-input").value.trim();
  const cli      = document.getElementById("local-cli-select").value;
  const policy   = document.getElementById("local-submit-policy")?.value || "";
  const apiKey         = document.getElementById("local-api-key")?.value || "";
  const tailorProvider = document.getElementById("local-tailor-provider")?.value || "";
  const tailorModel    = document.getElementById("local-tailor-model")?.value.trim() || "";
  const tailorKey      = document.getElementById("local-tailor-key")?.value || "";
  const handoffDir     = document.getElementById("local-handoff-dir")?.value.trim() || "";
  const sent = {};       // the same answers by control, for Review to compare with
  for (const id of Object.values(LOCAL_SETTINGS).flat()) sent[id] = localValue(id);

  // The Gemini free-tier answers are NOT sent from here. The checkbox and the
  // three rate-limit boxes moved to the Provider step, which posts them as the
  // user leaves it; omitting both fields is what tells the server to leave
  // GEMINI_FREE_TIER and config/gemini-limits.json exactly as that step wrote
  // them, rather than unsetting a flag this step never showed.
  btn.disabled = true;
  msgEl.hidden = true;
  try {
    const resp = await fetch("/api/onboard/local-config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ batch_provider: provider, batch_model: model, batch_cli: cli,
                             api_key: apiKey,
                             tailor_provider: tailorProvider, tailor_model: tailorModel,
                             tailor_api_key: tailorKey,
                             handoff_out_dir: handoffDir,
                             handoff_submit_policy: policy }),
    });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.detail || "save failed");
    Object.assign(localSaved, sent);
    // The keys are in .env now. One left in its box would be written again by
    // the next press, under whichever provider is chosen by then.
    for (const id of ["local-api-key", "local-tailor-key"]) {
      document.getElementById(id).value = localSaved[id] = "";
    }
    msgEl.textContent = `Saved to .env (${body.updated.join(", ")}). Changes take effect immediately.`
      + (body.warning ? ` Note: ${body.warning}` : "");
    msgEl.className = "action-msg " + (body.warning ? "warn" : "ok");
  } catch (e) {
    msgEl.textContent = String(e.message || e);
    msgEl.className = "action-msg error";
  }
  msgEl.hidden = false;
  btn.disabled = false;
});

// "Register browser bridge": tells the selected agent CLI where the Playwright
// MCP server is, which is what lets it drive a real browser. Safe to press
// before the CLI is installed — the registry answers with the install hint
// instead of failing, so the button is also how you find out you need one.
document.getElementById("register-bridge-btn")?.addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  const msg = document.getElementById("register-bridge-msg");
  const cli = document.getElementById("local-cli-select")?.value || "";
  const orig = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Registering…";
  try {
    const resp = await fetch("/api/agent-cli/register", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cli }),
    });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.detail || `registration failed (${resp.status})`);
    if (msg) msg.textContent = body.message || "Registered.";
  } catch (err) {
    if (msg) msg.textContent = String(err.message || err);
  } finally {
    btn.disabled = false;
    btn.textContent = orig;
  }
});

// "Browse…" beside the handoff-folder field: the server pops a native OS folder
// dialog (this UI is local) and returns the chosen path — browsers can't hand a
// page a folder's real path. Falls back to typing if no picker is available.
document.getElementById("local-handoff-browse")?.addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  const input = document.getElementById("local-handoff-dir");
  const orig = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Opening…";
  try {
    const resp = await fetch("/api/onboard/pick-folder", { method: "POST" });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.detail || "picker unavailable");
    if (body.path) input.value = body.path;   // "" = cancelled → leave the field as-is
  } catch {
    input.placeholder = "couldn't open a folder dialog — type the path here";
    input.focus();
  } finally {
    btn.disabled = false;
    btn.textContent = orig;
  }
});

// Danger zone: start over. Double-gated (a typed "RESET") since it's destructive
// and the cloud-cache deletion is irreversible.
const resetBtn = document.getElementById("reset-btn");
resetBtn.addEventListener("click", async () => {
  // Read the checkbox BEFORE prompting, and warn on BOTH paths — they fail in
  // opposite directions. Checked: the cloud cache deletion cannot be undone.
  // Unchecked: the cloud keeps its copy, so the next Refresh or daily run
  // merges this history straight back and the reset undoes itself (see
  // reset.py). A prompt that only covered one of those left the other silent.
  const clearCloud = document.getElementById("reset-clear-cloud").checked;
  const typed = prompt(
    "This wipes your job-search results (tracker, history, reports, queue, PDFs). " +
    "Your setup is kept and a snapshot is saved first.\n\n" +
    (clearCloud
      ? "The cloud state cache is also deleted — that part is IRREVERSIBLE."
      : "The cloud keeps its copy: the next Refresh or daily run will pull this " +
        "history back into the tracker.") +
    "\n\nType RESET to confirm:");
  if (typed !== "RESET") return;
  const msg = document.getElementById("reset-msg");
  const show = (text, kind) => { msg.hidden = false; msg.textContent = text; msg.className = "action-msg" + (kind ? " " + kind : ""); };
  resetBtn.disabled = true;
  show("Resetting…", "");
  try {
    const resp = await fetch("/api/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirm: "RESET", clear_cloud: clearCloud }),
    });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.detail || `reset failed (${resp.status})`);
    let txt = `Reset complete — wiped ${body.count} item(s); snapshot saved under .ui-cache/backups/.`;
    if (body.cloud) txt += ` Cleared ${body.cloud.deleted.length} cloud cache(s).`;
    if (body.cloud_error) txt += ` (Cloud not cleared: ${body.cloud_error})`;
    show(txt, "ok");
  } catch (e) {
    show(String(e.message || e), "error");
  } finally {
    resetBtn.disabled = false;
  }
});

renderStepper();
showStep(stepNamed("resume"));
// Ordered, not raced: the mode first, since it decides what is shown and how
// each answer below is worded; then the status call (repository variables),
// which has to have run before the sidecar prefill, or cloudVariableFields is
// still empty when prefillForm consults it and the precedence those two share
// is decided by which fetch happened to finish first. A caller the server
// refuses the wizard is told why and asked nothing more.
(async () => {
  await loadMode();
  if (!(await loadStatus())) return;
  await loadSavedConfig();
  loadLocalProviders();
})();
