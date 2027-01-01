"use strict";

// The board: tracker rows from /api/jobs as a sortable table or a Kanban whose
// moves write status, each role's rendered report, and the actions this server
// allows (/api/capabilities says which; a hosted board hides the rest).

let JOBS = [];
let sortKey = "score_value";
let sortDir = -1; // -1 = descending (highest score first by default)
let selectedNum = null;
let view = location.hash === "#ready" ? "ready" : "table"; // "table" | "board" | "ready"
let pending = 0;

// Kanban columns. A first-paint SEED, replaced at boot by the server's list
// (/api/capabilities), which career-ops' templates/states.yml owns — so an
// upstream state addition arrives on its own rather than needing an edit here.
// The seed must still track data.CANONICAL_STATES (test-enforced): it is what
// the board renders on before loadCaps() returns, and if that call fails.
let STATES = ["Evaluated", "Applied", "Responded", "Interview", "Offer", "Rejected", "Discarded", "SKIP", "Hired"];

// Statuses hidden by default: terminal/actioned states where no further action is needed.
const ACTIONED_STATUSES = new Set(["Applied", "Rejected", "Discarded", "SKIP", "Hired"]);
let hideActioned = localStorage.getItem("hideActioned") !== "false";

const els = {
  body: document.getElementById("jobs-body"),
  filter: document.getElementById("filter"),
  statusFilter: document.getElementById("status-filter"),
  hideActionedChk: document.getElementById("hide-actioned"),
  count: document.getElementById("count"),
  empty: document.getElementById("empty"),
  tablePane: document.getElementById("table-pane"),
  boardPane: document.getElementById("board-pane"),
  reportPane: document.getElementById("report-pane"),
  reportBody: document.getElementById("report-body"),
  reportClose: document.getElementById("report-close"),
  reportLink: document.getElementById("report-link"),
  reportStatus: document.getElementById("report-status"),
  viewTable: document.getElementById("view-table"),
  viewBoard: document.getElementById("view-board"),
  viewReady: document.getElementById("view-ready"),
  pushBtn: document.getElementById("push-btn"),
};

async function loadJobs() {
  const resp = await fetch("/api/jobs");
  const payload = await resp.json();
  JOBS = payload.rows || [];
  pending = payload.pending || 0;
  showSourceBanner(payload.source);
  populateStatusFilter();
  updatePushButton();
  render();
}

// When showing raw tracker-additions (the merge into applications.md didn't
// run), tell the user — statuses won't reflect any edits they've made.
function showSourceBanner(source) {
  const existing = document.getElementById("source-banner");
  if (existing) existing.remove();
  if (source !== "tracker-additions") return;
  const banner = document.createElement("div");
  banner.id = "source-banner";
  banner.className = "banner";
  banner.textContent =
    "Showing raw evaluation output (tracker-additions). applications.md " +
    "wasn't found, so status edits aren't reflected — the merge step may not " +
    "have run.";
  document.querySelector("header").appendChild(banner);
}

function populateStatusFilter() {
  const statuses = [...new Set(JOBS.map((j) => j.status).filter(Boolean))].sort();
  const there = new Set([...els.statusFilter.children].map((o) => o.value));
  for (const s of statuses) {
    if (there.has(s)) continue;
    const opt = document.createElement("option");
    opt.value = s;
    opt.textContent = s;
    els.statusFilter.appendChild(opt);
  }
}

// The evaluator's two lines (#208): "worth applying" and Skip. A first-paint
// SEED that /api/capabilities replaces at boot, like STATES; the seed must track
// _batch_common.APPLY_MIN_SCORE / SKIP_BELOW (test-enforced).
let SCORE_LINES = { apply: 4.0, skip: 3.0 };

function scoreClass(v) {
  if (v == null) return "score-none";
  if (v >= SCORE_LINES.apply) return "score-good";
  if (v >= SCORE_LINES.skip) return "score-mid";
  return "score-low";
}

function visibleRows() {
  const q = els.filter.value.trim().toLowerCase();
  const status = els.statusFilter.value;
  let rows = JOBS.filter((j) => {
    if (view === "ready" && !packetOf(j) && !applicationOf(j)) return false;
    if (view === "table" && hideActioned && ACTIONED_STATUSES.has(j.status_canonical)) return false;
    if (status && j.status !== status) return false;
    if (!q) return true;
    return [j.company, j.role, j.notes].some(
      (f) => (f || "").toLowerCase().includes(q)
    );
  });
  rows.sort((a, b) => {
    // Out-of-area roles sink below every reachable one FIRST, before the chosen
    // column is consulted (#180). The server derives `area` per row: non-empty
    // means the role needs a body in a metro none of the candidate's non-remote
    // search passes covers. It leads the comparator rather than being a sort
    // option because it is not a way of ordering the queue, it is whether the
    // role is takeable — the digest and the work-order rank it the same way, and
    // three surfaces disagreeing about the top of the list is the bug (#180).
    const aa = gated(a) ? 1 : 0, ba = gated(b) ? 1 : 0;
    if (aa !== ba) return aa - ba;
    if (view === "ready" && readyRank(a) !== readyRank(b)) return readyRank(a) - readyRank(b);
    let av = a[sortKey], bv = b[sortKey];
    // Nulls always sort to the bottom regardless of direction.
    if (av == null && bv == null) return 0;
    if (av == null) return 1;
    if (bv == null) return -1;
    if (typeof av === "string") { av = av.toLowerCase(); bv = bv.toLowerCase(); }
    if (av < bv) return -sortDir;
    if (av > bv) return sortDir;
    return 0;
  });
  return rows;
}

// Whether the day's run (pipeline/packets.py) got this role ready to apply to:
// "ready", "ask" (find out who the employer is first) or "". Marked Applied or
// skipped, it is off the list at once.
function packetOf(j) {
  return j.status_canonical === "Evaluated" ? j.packet || "" : "";
}

// The day's list: a form that only needs their yes, then the ones that need an answer
// from them or go by themselves, then those to apply to by hand, and last the ones to decide on.
function readyRank(j) {
  const state = applicationOf(j);
  if (state && state !== "by hand") return (state === "ready" && !j.application_goes) || state === "not sent" ? 0 : 1;
  return state || packetOf(j) === "ready" ? 2 : 3;
}

function render() {
  const packets = JOBS.filter((j) => packetOf(j) || applicationOf(j)).length;
  els.viewReady.hidden = !packets && !CAPS.packets && view !== "ready";
  els.viewReady.textContent = `📋 Ready (${packets})`;
  els.viewReady.classList.toggle("active", view === "ready");
  els.tablePane.hidden = view === "board";
  els.boardPane.hidden = view !== "board";
  els.viewTable.classList.toggle("active", view === "table");
  els.viewBoard.classList.toggle("active", view === "board");
  if (view === "board") renderBoard();
  else renderTable();
  showReadyBar();
  showCodeWanted();
}

function renderTable() {
  const rows = visibleRows();
  els.body.innerHTML = "";
  for (const j of rows) {
    const tr = document.createElement("tr");
    if (j.report_num && j.report_num === selectedNum) tr.classList.add("selected");
    const scoreText = j.score_value == null ? "—" : j.score_value.toFixed(1);
    tr.innerHTML = `
      <td class="num"><span class="score-pill ${scoreClass(j.score_value)}">${scoreText}</span></td>
      <td title="${escapeAttr(j.company)}">${escapeHtml(j.company)}</td>
      <td title="${escapeAttr(j.role)}">${escapeHtml(j.role)}${areaTag(j)}${skipTag(j)}${neverTag(j)}${askTag(j)}${applicationTag(j)}</td>
      <td><span class="status-badge">${escapeHtml(j.status)}</span></td>
      <td>${escapeHtml(j.date)}</td>`;
    tr.addEventListener("click", () => openReport(j));
    els.body.appendChild(tr);
  }
  els.count.textContent = `${rows.length} of ${JOBS.length} role${JOBS.length === 1 ? "" : "s"}`;
  const none = view === "ready" && !rows.length;
  els.empty.hidden = JOBS.length !== 0 && !none;
  els.empty.textContent = JOBS.length && none
    ? "Nothing is waiting to be sent. The next ones are prepared once a day."
    : "No evaluated roles yet. Run the pipeline, then refresh.";
}

function renderBoard() {
  const rows = visibleRows();
  // Bucket by canonical status.
  const buckets = Object.fromEntries(STATES.map((s) => [s, []]));
  // Unknown statuses land in the first column. Not a hardcoded "Evaluated":
  // STATES comes from the server now, and a localized or reordered vocabulary
  // need not contain that label at all — indexing it blind would throw and take
  // the whole board down.
  const fallbackCol = STATES[0];
  for (const j of rows) {
    const col = STATES.includes(j.status_canonical) ? j.status_canonical : fallbackCol;
    if (buckets[col]) buckets[col].push(j);
  }
  els.boardPane.innerHTML = "";
  for (const state of STATES) {
    const col = document.createElement("div");
    col.className = "kanban-col";
    col.dataset.status = state;
    const cards = buckets[state];
    col.innerHTML = `<h3>${state} <span class="col-count">${cards.length}</span></h3>`;
    const list = document.createElement("div");
    list.className = "kanban-cards";
    for (const j of cards) list.appendChild(makeCard(j));
    col.appendChild(list);
    wireColumnDrop(col);
    els.boardPane.appendChild(col);
  }
  els.count.textContent = `${rows.length} of ${JOBS.length} role${JOBS.length === 1 ? "" : "s"}`;
}

// The one-line reason a role is at the bottom, so "why is this last" never
// needs the report open. Blank for every reachable role, like the work-order's
// Where column: a mark that fires on most rows is wallpaper.
// The out-of-area verdict answers "should I open this next", not "what is true
// about this row forever". A role someone APPLIED to — deliberately, or after
// negotiating remote — is past that question, so it keeps its place and loses
// the tag; the digest and the work-order scope themselves to Evaluated rows the
// same way, and a badge you cannot clear on a card you already actioned is the
// wallpaper this mark exists to avoid.
function gated(j) {
  return Boolean(j.area) && j.status_canonical === "Evaluated";
}

function areaTag(j) {
  if (!gated(j)) return "";
  return ` <span class="area-tag" title="${escapeAttr(
    "Needs someone on site outside your search area: " + j.area
  )}">\u26a0 ${escapeHtml(j.area)}</span>`;
}

// The evaluator's own Skip (#183), which the server reads off the row's
// `Decision: Skip` mark. Shown, never hidden: the work-order and the cover-letter
// and résumé runs leave the role out, and the board is where the person sees
// that and can overrule it. Scoped to Evaluated rows for the area tag's reason:
// past Evaluated, the role is no longer waiting on that question.
//
// Overruling it is a status WRITE — the server appends the by-hand mark that
// lifts the Skip (`by_hand_note_for`) — so on a tagged row writing the status it
// already has is not a no-op: dropping the card back on Evaluated is how a
// person puts the role back in the queue, and both write paths let it through.
function skipTagged(j) {
  return Boolean(j.skip_decided) && j.status_canonical === "Evaluated";
}

function skipTag(j) {
  if (!skipTagged(j)) return "";
  return ` <span class="skip-tag" title="${escapeAttr(
    "The evaluation decided Skip, so the work-order and the cover-letter and " +
    "résumé runs leave this role out. To overrule it, drop this card on " +
    "Evaluated again on the board (or pick another status and then Evaluated " +
    "in the report pane). The next work-order built here includes it; Push " +
    "sends the change to the cloud."
  )}">Evaluator: Skip</span>`;
}

// An employer on the person's never-apply list. The row stays on the board, so an
// application already sent is still tracked; nothing new is prepared for it.
function neverTag(j) {
  if (!j.never_apply) return "";
  return ` <span class="skip-tag" title="${escapeAttr(
    "This employer is on your never-apply list (never_apply in your search " +
    "settings, or the list in Auto), so no kit, letter, r\u00e9sum\u00e9 or work-order is made for it."
  )}">Never apply</span>`;
}

// A recruiter's posting that doesn't name the employer: nothing is prepared
// until the person has found out who it is.
function askTag(j) {
  if (packetOf(j) !== "ask") return "";
  return ` <span class="skip-tag" title="${escapeAttr(
    "The posting doesn't say who the employer is. Ask before you apply.")}">Who is the employer?</span>`;
}

function makeCard(j) {
  const card = document.createElement("div");
  card.className = "kanban-card" + (j.pending ? " pending" : "");
  card.draggable = true;
  card.dataset.num = j.num;
  const scoreText = j.score_value == null ? "—" : j.score_value.toFixed(1);
  card.innerHTML = `
    <div class="card-top">
      <span class="card-company">${escapeHtml(j.company)}</span>
      <span class="score-pill ${scoreClass(j.score_value)}">${scoreText}</span>
    </div>
    <div class="card-role">${escapeHtml(j.role)}</div>${areaTag(j)}${skipTag(j)}${neverTag(j)}${applicationTag(j)}`;
  card.addEventListener("click", () => openReport(j));
  card.addEventListener("dragstart", (e) => {
    card.classList.add("dragging");
    e.dataTransfer.setData("text/plain", String(j.num));
    e.dataTransfer.effectAllowed = "move";
  });
  card.addEventListener("dragend", () => card.classList.remove("dragging"));
  return card;
}

function wireColumnDrop(col) {
  col.addEventListener("dragover", (e) => { e.preventDefault(); col.classList.add("dragover"); });
  col.addEventListener("dragleave", () => col.classList.remove("dragover"));
  col.addEventListener("drop", async (e) => {
    e.preventDefault();
    col.classList.remove("dragover");
    const num = e.dataTransfer.getData("text/plain");
    const newStatus = col.dataset.status;
    const job = JOBS.find((j) => String(j.num) === String(num));
    // The same column is a no-op, except on a tagged Skip (`skipTagged`).
    if (!job || (job.status_canonical === newStatus && !skipTagged(job))) return;
    await changeStatus(job, newStatus);
    if (job === appUi.job) rereadApplication();
  });
}

// Whether the server took the change (the apply kit's Mark Applied and Skip say so).
async function changeStatus(job, newStatus) {
  const before = { status: job.status, status_canonical: job.status_canonical,
                   pending: job.pending, skip_decided: job.skip_decided };
  // Optimistic: update in-memory + re-render immediately.
  job.status = newStatus;
  job.status_canonical = newStatus;
  job.pending = true;
  // Any status set by hand on an evaluator-Skip row records the lift (#183).
  if (job.skip_decided) job.skip_decided = false;
  render();
  try {
    // The row's identity, posting URL and req id ride with its number: a
    // Refresh renumbers rows the cloud lacks, so in a tab opened before it the
    // number can name another row, even a second req with the same title —
    // the server checks them all, and answers 409 (we reload) if the row is gone.
    const resp = await fetch("/api/status", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ num: String(job.num), status: newStatus,
                             company: job.company || "", role: job.role || "",
                             url: job.posting_url || "", req: job.req_id || "" }),
    });
    // Behind the sign-in proxy an expired session's answer is the sign-in page.
    if (resp.redirected) throw new Error(SIGNED_OUT);
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.detail || "status update failed");
    if (Number.isFinite(body.pending)) pending = body.pending;
    updatePushButton();
    return true;
  } catch (e) {
    showAction(requestFailedText(e), "error");
    // Put the row back as it was, then resync. A resync that cannot reach the
    // board either leaves JOBS as it is, and the row written above would
    // show a status nothing saved (the kit's Mark Applied among the rest).
    Object.assign(job, before);
    if (job === selectedJob && STATES.includes(before.status_canonical)) {
      els.reportStatus.value = before.status_canonical;
    }
    await loadJobs().catch(() => render());
    return false;
  }
}

function updatePushButton() {
  if (pending > 0) {
    els.pushBtn.hidden = false;
    els.pushBtn.textContent = `⇧ Push ${pending} change${pending === 1 ? "" : "s"}`;
  } else {
    els.pushBtn.hidden = true;
  }
}

let selectedJob = null;

async function openReport(job) {
  if (!job.report_num) return;
  selectedNum = job.report_num;
  selectedJob = job;
  resetSkillPanel();
  resetKit();
  resetApplication();
  resetPrep();
  // A kit the server could not build when the page loaded may be buildable
  // now (a key saved in ⚙ Setup since), so a blocked kit asks again.
  if (kitBlocked(kitFeature())) refreshKitFeature();
  render();
  // The posting the row's newest evaluation read, as the server picks it out of
  // Notes (data.extract_url): a re-evaluated row still lists its old one first.
  showPostingLink(job.posting_url);
  els.reportStatus.value = STATES.includes(job.status_canonical) ? job.status_canonical : STATES[0];
  els.reportPane.hidden = false;
  loadPrepFor(job);
  // From the day's list a role opens on what it is applied to with.
  if (view === "ready" && !["", "by hand"].includes(applicationOf(job))) openApplication(job);
  else if (view === "ready" && !kitUi.btn.hidden && !kitUi.btn.classList.contains(MODE_OFF)) openKit(job);
  await showReportBody(job);
}

// "Open posting", shown only when the posting is known: with no address the
// link would open a second copy of the board.
function showPostingLink(url) {
  els.reportLink.hidden = !url;
  els.reportLink.href = url || "#";
}

// What the report area shows: bumped by each thing put there, so a report that
// answers after the interview prep was put in its place does not replace it.
let reportBodyShown = 0;

// The row's evaluation report, in the report area.
async function showReportBody(job) {
  const shown = ++reportBodyShown;
  els.reportBody.innerHTML = "<p class='empty'>Loading…</p>";
  try {
    const resp = await fetch(`/api/reports/${encodeURIComponent(job.report_num)}`);
    const html = resp.ok
      ? await resp.text()
      : `<p class='empty'>${escapeHtml(await reportMissing(resp))}</p>`;
    if (shown !== reportBodyShown) return;
    els.reportBody.innerHTML = html;
    linksOpenAside(els.reportBody);
    // Fallback: rows evaluated before the URL-into-notes splice landed (or
    // produced by a provider that ignored the splice) have no URL in the
    // tracker's notes cell, so posting_url is "" and the link is hidden. The
    // server sends the posting the report's own header names with the report.
    if (resp.ok && els.reportLink.hidden) showPostingLink(resp.headers.get("X-Posting-Url"));
  } catch (e) {
    if (shown !== reportBodyShown) return;
    els.reportBody.innerHTML = `<p class='empty'>Error loading report: ${escapeHtml(String(e))}</p>`;
  }
}

// Links in a report or an interview prep open beside the board rather than in
// its place, so following one — the prep's research list is a list of them —
// does not leave the role. Set on the server's inert markup once it is in the
// page, as attributes: no markup is written.
function linksOpenAside(root) {
  for (const a of root.querySelectorAll('a[href^="http"]')) {
    a.target = "_blank";
    a.rel = "noopener noreferrer";
  }
}

// Why the report pane has no report. One the cloud's tracker links that has
// not been copied to this install yet (`not_here_yet`, the usual case on a
// board attached mid-history) gets the server's own sentence, since "not
// found" reads as lost; anything else reads as it always has.
async function reportMissing(resp) {
  const body = await resp.json().catch(() => ({}));
  return body.not_here_yet && body.detail ? body.detail : "Report not found.";
}

function escapeHtml(s) {
  return (s || "").replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
}
function escapeAttr(s) {
  return escapeHtml(s).replace(/"/g, "&quot;");
}

// Sorting: click a header to sort; click again to flip direction.
document.querySelectorAll("th[data-sort]").forEach((th) => {
  th.addEventListener("click", () => {
    const key = th.dataset.sort;
    if (sortKey === key) {
      sortDir = -sortDir;
    } else {
      sortKey = key;
      sortDir = key === "score_value" ? -1 : 1; // scores default high→low, text A→Z
    }
    document.querySelectorAll("th[data-sort]").forEach((h) => {
      h.classList.remove("sorted-asc", "sorted-desc");
    });
    th.classList.add(sortDir === 1 ? "sorted-asc" : "sorted-desc");
    render();
  });
});

els.filter.addEventListener("input", render);
els.statusFilter.addEventListener("change", render);
els.hideActionedChk.checked = hideActioned;
els.hideActionedChk.addEventListener("change", () => {
  hideActioned = els.hideActionedChk.checked;
  localStorage.setItem("hideActioned", hideActioned);
  render();
});
function closeReportPane() {
  els.reportPane.hidden = true;
  selectedNum = null;
  resetKit();
  resetApplication();
  resetPrep();
  render();
}
els.reportClose.addEventListener("click", closeReportPane);

els.viewTable.addEventListener("click", () => { view = "table"; render(); });
els.viewBoard.addEventListener("click", () => { view = "board"; render(); });
els.viewReady.addEventListener("click", () => { view = "ready"; render(); });

// Populate the report-pane status select, then wire its change event to the
// same persistence path the kanban uses (optimistic update + pending push).
// Rebuilt when the server's state list lands, so the picker can't offer a
// status /api/status would 400 — or omit one the tracker already uses.
function buildStatusOptions() {
  els.reportStatus.innerHTML = "";
  for (const s of STATES) {
    const opt = document.createElement("option");
    opt.value = s;
    opt.textContent = s;
    els.reportStatus.appendChild(opt);
  }
}
buildStatusOptions();
els.reportStatus.addEventListener("change", () => {
  if (!selectedJob) return;
  const newStatus = els.reportStatus.value;
  // The drop handler's rule. A <select> fires no change event for the option
  // already chosen, so from here a tagged Skip is lifted by picking another
  // status and then Evaluated — which the tag's tooltip says.
  if (selectedJob.status_canonical === newStatus && !skipTagged(selectedJob)) return;
  changeStatus(selectedJob, newStatus).then(rereadApplication);
});

// ── Cloud actions (gh-backed) ────────────────────────────────────────────

const refreshBtn = document.getElementById("refresh-btn");
const runBtn = document.getElementById("run-btn");
const actionMsg = document.getElementById("action-msg");

function showAction(text, kind) {
  actionMsg.textContent = text;
  actionMsg.className = "action-msg" + (kind ? " " + kind : "");
  actionMsg.hidden = false;
}

async function postAction(path) {
  const resp = await fetch(path, { method: "POST" });
  // Behind the sign-in proxy an expired session's answer is the sign-in page.
  if (resp.redirected) throw new Error(SIGNED_OUT);
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(body.detail || `${path} failed (${resp.status})`);
  return body;
}

refreshBtn.addEventListener("click", async () => {
  refreshBtn.disabled = true;
  showAction("Downloading latest results from GitHub…", "");
  try {
    const r = await postAction("/api/refresh");
    await loadJobs();
    let msg = `Loaded results from run #${r.run_id}${r.title ? " — " + r.title : ""}.`;
    if (r.backfilled) {
      // Report files the tracker linked and this install lacked, copied in
      // from the copy's newest Export Reports run. Reports still missing, or
      // an export that could not be applied, are not mentioned: nobody on a
      // board can dispatch one, and the report pane says why where they look.
      msg += ` Added ${r.backfilled} report${r.backfilled === 1 ? "" : "s"} from your ` +
             "copy's report export.";
    }
    if (r.kept_statuses) {
      // A status set here on a role the cloud has only now picked up: the
      // cloud's copy still says Evaluated, so it is kept as a pending change.
      msg += ` Kept ${r.kept_statuses} status${r.kept_statuses === 1 ? "" : "es"} you set ` +
             `on roles the cloud just picked up${r.push ? "." : " — press Push to send them."}`;
    }
    if (r.requeued) {
      // Changes already pushed or saved that did not land where they were
      // meant to (a renumbered cloud row, a tracker rewritten after a save).
      msg += ` ${r.requeued} change${r.requeued === 1 ? " you" : "s you"} pushed or saved ` +
             "earlier didn't stick and " + (r.requeued === 1 ? "is" : "are") +
             " pending again" + (r.push ? "." : ` — press Push to send ${r.requeued === 1 ? "it." : "them."}`);
    }
    // A card added here for a job the cloud has another card for: the server's
    // sentence names what this pull took off the board, or nothing would.
    if (r.taken_off) msg += ` ${r.taken_off}`;
    if (r.warning) msg += ` ${r.warning}`;
    // Where a Refresh also sends what is waiting (PUSH_ON_REFRESH).
    const sent = r.push ? pushDoneText(r.push) : { text: r.push_waits || "", kind: "" };
    if (sent.text) msg += ` ${sent.text}`;
    showAction(msg, r.warning || sent.kind === "error" ? "error" : "ok");
  } catch (e) {
    showAction(requestFailedText(e), "error");
  } finally {
    refreshBtn.disabled = false;
  }
});

// ▶ Run now starts the copy's daily on GitHub (/api/run). Before anything is
// started the page asks what is in its way and what the last run took
// (/api/run/status — one gh call, made on the press: nothing polls it), so a
// run in the way is named with when it began, and the confirmation says what a
// run costs of the account's free Actions minutes. A server that cannot start
// one (features.run_daily) is explained on the click: the button stays
// enabled, since a disabled one gives no reason and a phone has no hover.
const RUN_STARTED = "Started on GitHub. New roles show up here after it finishes and the board refreshes.";

// A time as the browser's own locale writes it, or "" for one it cannot read.
function localWhen(iso) {
  const d = new Date(iso || "");
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleString();
}

// What a run in the way is said as: the server's sentence, and when it began.
function runBusyText(body) {
  const run = Array.isArray(body.busy) ? body.busy[0] : null;
  const when = run ? localWhen(run.created_at) : "";
  const began = run && run.status === "in_progress" ? "started" : "queued";
  return (body.detail || "Something is already running on GitHub — try again in a few minutes.")
    + (when ? ` (${began} ${when})` : "");
}

// The confirmation before a run starts: what it is, and when the last one
// ended and how much of the account's free minutes it took.
function runConfirmText(status) {
  // The server's figure (the digest's MONTHLY_MINUTES), never a copy here.
  const budget = Number.isFinite(status.monthly_minutes)
    ? `your GitHub account's ${status.monthly_minutes.toLocaleString()} free minutes a month`
    : "your GitHub account's free minutes";
  const usual = `A run usually takes 10 minutes to 2 hours of ${budget}.`;
  const last = status.last;
  const when = last ? localWhen(last.updated_at) : "";
  let cost = usual;
  if (when) {
    const ended = last.conclusion === "success" ? "finished"
      : last.conclusion === "cancelled" ? "was cancelled" : "failed";
    cost = Number.isFinite(last.minutes) && last.minutes > 0
      ? `Your last run ${ended} ${when} and took about ${last.minutes} minute`
        + `${last.minutes === 1 ? "" : "s"} of ${budget}.`
      : `Your last run ${ended} ${when}. ${usual}`;
  }
  return "Search for new jobs now? This starts a run on GitHub, like the daily one. "
    + `${cost} New roles show up here after the next Refresh.`;
}

async function startCloudRun() {
  const f = CAPS.features && CAPS.features.run_daily;
  if (f && f.available === false) {
    showAction(f.message || "Starting a search isn't set up on this server yet.", "error");
    return;
  }
  runBtn.disabled = true;
  try {
    showAction("Checking GitHub…", "");
    const asked = await fetch("/api/run/status");
    // Behind the sign-in proxy an expired session's answer is the sign-in
    // page: read as an answer, it says nothing is in the way, and the start
    // that follows never reaches the board but reads as started.
    if (asked.redirected) throw new Error(SIGNED_OUT);
    const status = await asked.json().catch(() => ({}));
    if (!asked.ok) throw new Error(status.detail || `Couldn't check GitHub (${asked.status}).`);
    if (Array.isArray(status.busy) && status.busy.length) {
      showAction(runBusyText(status), "error");
      return;
    }
    if (!confirm(runConfirmText(status))) {
      actionMsg.hidden = true;
      return;
    }
    showAction("Starting a search on GitHub…", "");
    const resp = await fetch("/api/run", { method: "POST" });
    if (resp.redirected) throw new Error(SIGNED_OUT);
    const body = await resp.json().catch(() => ({}));
    if (resp.status === 409) {
      showAction(runBusyText(body), "error");
      return;
    }
    if (!resp.ok) throw new Error(body.detail || `Couldn't start a run (${resp.status}).`);
    showAction(RUN_STARTED, "ok");
  } catch (e) {
    showAction(requestFailedText(e), "error");
  } finally {
    runBtn.disabled = false;
  }
}

runBtn.addEventListener("click", startCloudRun);

// Template self-update: reveal the button only when this copy is behind the
// maintainer's template. The check is best-effort (silent on error / offline).
const updateBtn = document.getElementById("update-btn");
async function checkTemplateUpdate() {
  // Hidden by the server's mode: the check would spend its gh API calls for nothing.
  if (updateBtn.classList.contains(MODE_OFF)) return;
  try {
    const r = await fetch("/api/template/status").then((x) => x.json());
    updateBtn.hidden = !r.available;
  } catch { /* offline or no gh — leave the button hidden */ }
}

updateBtn.addEventListener("click", async () => {
  if (!confirm("Update this app to the latest template version? This merges the template into your local clone and pushes to your cloud copy.")) return;
  updateBtn.disabled = true;
  showAction("Updating from the template…", "");
  try {
    const r = await postAction("/api/template/update");
    updateBtn.hidden = true;
    showAction(r.updated
      ? "Updated. Restart the UI (run-ui) to load the new code."
      : "Already up to date.", "ok");
  } catch (e) {
    // 409 = merge conflict; the detail explains how to resolve it.
    showAction(String(e.message || e), "error");
  } finally {
    updateBtn.disabled = false;
  }
});

// ── local pipeline run ─────────────────────────────────────────────────────

const localRun = {
  btn: document.getElementById("run-local-btn"),
  panel: document.getElementById("local-run-panel"),
  passes: document.getElementById("local-passes"),
  evaluate: document.getElementById("local-evaluate"),
  start: document.getElementById("local-start"),
  cancel: document.getElementById("local-cancel"),
  stages: document.getElementById("local-stages"),
  log: document.getElementById("local-log"),
  timer: null,
};

localRun.btn.addEventListener("click", () => {
  localRun.panel.hidden = !localRun.panel.hidden;
});

// Set a <pre>'s content to a streamed log tail, keeping the view pinned to the
// bottom only when the user is already there (so they can scroll up to read
// without being yanked back down). Shared by the local-run and handoff logs.
function renderLogTail(el, tail) {
  el.hidden = !tail;
  if (!tail) return;
  const atBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 8;
  el.textContent = tail;
  if (atBottom) el.scrollTop = el.scrollHeight;
}

function renderLocalStatus(s) {
  const running = s.running;
  localRun.start.hidden = running;
  localRun.cancel.hidden = !running;
  localRun.passes.disabled = running;
  localRun.evaluate.disabled = running;
  localRun.btn.textContent = running ? `⏳ ${s.stage || "starting"}…` : "💻 Run local";
  if (s.stages && (running || s.exit_code !== null)) {
    localRun.stages.hidden = false;
    localRun.stages.innerHTML = s.stages.map((st) => {
      const seen = (s.stages_seen || []).includes(st);
      const current = st === s.stage && running;
      return `<span class="stage${seen ? " seen" : ""}${current ? " current" : ""}">${st}</span>`;
    }).join("<span class=\"stage-sep\">→</span>");
  }
  renderLogTail(localRun.log, s.log_tail);
}

async function pollLocalRun() {
  clearTimeout(localRun.timer);
  let s;
  try {
    const resp = await fetch("/api/run-local/status");
    s = await resp.json();
  } catch (_) {
    localRun.timer = setTimeout(pollLocalRun, 4000);  // network blip — keep polling
    return;
  }
  renderLocalStatus(s);
  if (s.running) {
    localRun.timer = setTimeout(pollLocalRun, 2500);
    return;
  }
  if (s.exit_code === null) return;        // never started this session
  if (s.ok) {
    try {
      // The UI always reads the local career-ops, so the fresh run shows on reload.
      await loadJobs();
      showAction("Local pipeline run finished — showing local results.", "ok");
    } catch (e) {
      showAction(String(e.message || e), "error");
    }
  } else if (localRun.wasCancelled) {
    localRun.wasCancelled = false;         // cancel already showed its message
  } else if (s.merge_not_clean) {
    // Every stage ran and what did merge is in the tracker, so show it; the
    // log names what did not.
    try { await loadJobs(); } catch (_) { /* the message below is the point */ }
    showAction("Local pipeline run finished, but the tracker merge was not clean"
      + (localPanelShown() ? " — see the log below the toolbar for what did not merge." : "."), "error");
    localRun.panel.hidden = false;
  } else {
    showAction(`Local pipeline run failed (exit ${s.exit_code})`
      + (localPanelShown() ? " — see the log below the toolbar." : "."), "error");
    localRun.panel.hidden = false;
  }
}

// Whether the run-local panel — the run's log, the search-config editor — can
// be shown. A hosted board puts it away with Run local (applyMode's
// MODE_COMPANIONS), while an admin's run still reaches a viewer's page through
// the resume-poll at boot, and a message pointing at a log nobody there can
// open sends them looking for nothing.
function localPanelShown() {
  return !localRun.panel.classList.contains(MODE_OFF);
}

localRun.start.addEventListener("click", async () => {
  localRun.start.disabled = true;
  // Fresh run: clear any stale cancel flag from a prior run so it can't swallow
  // THIS run's failure toast (the flag is only meant to suppress the toast for
  // the run the user actually cancelled).
  localRun.wasCancelled = false;
  try {
    const resp = await fetch("/api/run-local", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ passes: localRun.passes.value, evaluate: localRun.evaluate.checked }),
    });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.detail || `run-local failed (${resp.status})`);
    showAction("Local pipeline run started.", "ok");
    pollLocalRun();
  } catch (e) {
    showAction(String(e.message || e), "error");
  } finally {
    localRun.start.disabled = false;
  }
});

localRun.cancel.addEventListener("click", async () => {
  if (!confirm("Cancel the running local pipeline?")) return;
  try {
    localRun.wasCancelled = true;
    await postAction("/api/run-local/cancel");
    showAction("Local pipeline run cancelled.", "");
  } catch (e) {
    showAction(String(e.message || e), "error");
  }
  pollLocalRun();
});

// Resume polling if a run is already in progress (e.g. the page was reloaded).
fetch("/api/run-local/status").then((r) => r.json()).then((s) => {
  if (s.running) {
    localRun.panel.hidden = false;
    renderLocalStatus(s);
    localRun.timer = setTimeout(pollLocalRun, 2500);
  }
}).catch(() => {});

// ── local search-config override ───────────────────────────────────────────
// A full standalone search config for local runs that diverges from the
// cloud-shared config. orchestrate auto-prefers config/search.local.yml when it
// exists, so this only affects THIS machine's runs — cloud stays on search.yml.

const localSearch = {
  status: document.getElementById("local-search-status"),
  edit: document.getElementById("local-search-edit"),
  editor: document.getElementById("local-search-editor"),
  text: document.getElementById("local-search-text"),
  save: document.getElementById("local-search-save"),
  clear: document.getElementById("local-search-clear"),
  msg: document.getElementById("local-search-msg"),
  active: false,
};

function renderLocalSearchStatus() {
  localSearch.status.textContent = localSearch.active
    ? "Local runs use: search.local.yml (override active)"
    : "Local runs use: search.yml (same as cloud)";
  // Nothing to revert to when no override exists.
  localSearch.clear.hidden = !localSearch.active;
}

async function loadLocalSearch() {
  try {
    const resp = await fetch("/api/local-search");
    // A refusal (a hosted board's viewer: the read is the machine's) is
    // "unknown", not "no override".
    if (!resp.ok) throw new Error(`local-search ${resp.status}`);
    const body = await resp.json();
    localSearch.active = !!body.active;
    localSearch.text.value = body.content || "";
    renderLocalSearchStatus();
  } catch (_) {
    // State unknown — don't offer a delete against it, and don't leave the
    // clear button in whatever state the last render left it.
    localSearch.active = false;
    localSearch.status.textContent = "Search config: unavailable";
    localSearch.clear.hidden = true;
  }
}

localSearch.edit.addEventListener("click", () => {
  localSearch.editor.hidden = !localSearch.editor.hidden;
  localSearch.msg.textContent = "";
});

localSearch.save.addEventListener("click", async () => {
  localSearch.save.disabled = true;
  localSearch.msg.textContent = "Saving…";
  try {
    const resp = await fetch("/api/local-search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content: localSearch.text.value }),
    });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.detail || `save failed (${resp.status})`);
    localSearch.active = true;
    renderLocalSearchStatus();
    localSearch.msg.textContent = body.warning || "Saved — local runs now use this override.";
  } catch (e) {
    localSearch.msg.textContent = String(e.message || e);
  } finally {
    localSearch.save.disabled = false;
  }
});

localSearch.clear.addEventListener("click", async () => {
  if (!confirm("Delete the local override so local runs use your cloud search config?")) return;
  localSearch.clear.disabled = true;
  try {
    const resp = await fetch("/api/local-search", { method: "DELETE" });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.detail || `delete failed (${resp.status})`);
    await loadLocalSearch();   // re-seed the editor from the cloud config; sets active=false
    localSearch.msg.textContent = "Reverted to cloud config.";
  } catch (e) {
    localSearch.msg.textContent = String(e.message || e);
  } finally {
    localSearch.clear.disabled = false;
  }
});

// Asked at boot once capabilities have landed (below). The editor sits in the
// run-local panel, and where a hosted board puts that away its read is the
// machine's own (_LOCAL_ONLY_READS): asked anyway, every page load logged a
// 403 for a panel nobody there can open.
function loadLocalSearchIfShown() {
  if (localPanelShown()) loadLocalSearch();
}

// ── tracker liveness re-check ──────────────────────────────────────────────

const recheckUi = {
  btn: document.getElementById("recheck-btn"),
  label: "🩺 Re-check liveness",
  timer: null,
};

function renderRecheck(s) {
  recheckUi.btn.disabled = s.running;
  // Number.isFinite so a total of 0 still shows "0/0" (a `?` falsy-test would
  // drop the denominator); total is null only before the first progress tick.
  recheckUi.btn.textContent = s.running
    ? `⏳ Re-checking ${Number.isFinite(s.total) ? `${s.checked}/${s.total}` : s.checked}…`
    : recheckUi.label;
}

async function pollRecheck() {
  clearTimeout(recheckUi.timer);
  let s;
  try {
    s = await (await fetch("/api/recheck-liveness/status")).json();
  } catch (_) {
    recheckUi.timer = setTimeout(pollRecheck, 4000);   // network blip — keep polling
    return;
  }
  renderRecheck(s);
  if (s.running) {
    recheckUi.timer = setTimeout(pollRecheck, 2000);
    return;
  }
  if (!s.done) return;                                 // nothing ran this session
  // Either way the Discards on disk show: a drain can fail mid-way after
  // earlier cycles already marked closed roles Discarded.
  if (s.ok || s.discarded) await loadJobs().catch(() => {});
  showAction(recheckDoneText(s), s.ok ? "ok" : "error");
}

// What a finished sweep is said as. The Discards are pending changes on this
// board until Push sends them, and the sentence names them, since the Indeed
// caveat can stand between the count and it.
function recheckDoneText(s) {
  const n = s.discarded || 0;
  const push = n
    ? ` Press Push to send ${n === 1 ? "that Discard" : "those Discards"} to your cloud copy.`
    : "";
  if (!s.ok) {
    // A failed drain still reports the partial progress it wrote, rather than
    // a bare "failed". A hosted board's error is a sentence of its own; a
    // local one is the exception's text.
    const error = String(s.error || "");
    const said = /[.!?]$/.test(error) ? error
      : `Liveness re-check failed${error ? `: ${error}` : ""}.`;
    const partial = n
      ? ` ${n} closed posting${n === 1 ? "" : "s"} marked Discarded before it stopped.`
      : "";
    return said + partial + push;
  }
  // Roles fetched this run but not conclusively read (uncertain or
  // rate-limited) aren't "still open" — subtract them so a throttled sweep
  // can't masquerade as a clean all-open result.
  const caveats = [];
  if (s.unconfirmed) caveats.push(`${s.unconfirmed} couldn't be reached`);
  if (s.throttled) caveats.push(`${s.throttled} rate-limited (will retry)`);
  if (s.deferred) caveats.push(`${s.deferred} deferred to a later run`);
  if (s.unverifiable) caveats.push(`${s.unverifiable} skipped (can't verify automatically, e.g. Glassdoor)`);
  if (s.indeed_unchecked) {
    caveats.push(`${s.indeed_unchecked} Indeed role${s.indeed_unchecked === 1 ? "" : "s"} not `
      + "checked — this server can't check Indeed; the daily run does");
  }
  const tail = caveats.length ? ` ${caveats.join(", ")}.` : "";
  const open = s.checked - (s.unconfirmed || 0) - (s.throttled || 0);
  if (n) {
    return `Liveness re-check: ${n} closed posting${n === 1 ? "" : "s"} marked Discarded `
      + `(of ${s.checked} checked).${tail}${push}`;
  }
  // Nothing checked is not nothing open: on a hosted board whose roles are all
  // on Indeed every sweep checks none, and "0 roles confirmed still open" read
  // as "none of my roles are open". With no caveat, no role was due (each was
  // checked within the min-age window, or there are none).
  if (!s.checked) {
    return tail ? `Liveness re-check: no roles could be checked.${tail}`
      : "Liveness re-check: no roles were due for a check.";
  }
  return tail
    ? `Liveness re-check: ${open} role${open === 1 ? "" : "s"} confirmed still open.${tail}`
    : `Liveness re-check: all ${s.checked} role${s.checked === 1 ? "" : "s"} still open.`;
}

// Explained on the click, as ▶ Run now is, when this server cannot check
// postings at all (features.recheck).
async function startRecheck() {
  const f = CAPS.features && CAPS.features.recheck;
  if (f && f.available === false) {
    showAction(f.message || "Re-checking isn't set up on this server yet.", "error");
    return;
  }
  recheckUi.btn.disabled = true;
  try {
    const resp = await fetch("/api/recheck-liveness", { method: "POST" });
    // An expired session's sign-in page is no answer: nothing was started.
    if (resp.redirected) throw new Error(SIGNED_OUT);
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.detail || `re-check failed (${resp.status})`);
    showAction("Liveness re-check started…", "ok");
    pollRecheck();
  } catch (e) {
    recheckUi.btn.disabled = false;
    showAction(requestFailedText(e), "error");
  }
}

recheckUi.btn.addEventListener("click", startRecheck);

// Resume polling if a sweep is already in progress (e.g. the page was reloaded).
fetch("/api/recheck-liveness/status").then((r) => r.json()).then((s) => {
  if (s.running) { renderRecheck(s); recheckUi.timer = setTimeout(pollRecheck, 2000); }
}).catch(() => {});

// What a Push that went through is said as, and in which colour.
function pushDoneText(r) {
  const parts = [];
  if (r.pushed > 0) {
    // The cloud cache is updated immediately by edit-tracker, but it only
    // shows up in a downloaded artifact after the next pipeline run — so set
    // that expectation instead of implying it's instantly visible on Refresh.
    parts.push(`Pushed ${r.pushed} change${r.pushed === 1 ? "" : "s"} to the cloud tracker. ` +
               "They stay shown here and will appear in the tracker after the next pipeline run.");
  }
  if (r.saved_locally > 0) {
    // Roles only this board has (added here, from a local run, a second req
    // for a title the cloud has, told apart by req ids): the cloud tracker
    // has no row to send them to, so they are saved here instead.
    parts.push(`Saved ${r.saved_locally} change${r.saved_locally === 1 ? "" : "s"} on this ` +
               "board — roles the cloud tracker doesn't have yet.");
  }
  if (r.save_failed > 0) {
    // They matched a row only this board has, and the tracker file could not
    // be written (another program holding it open): a disk problem, not a row one.
    parts.push(`${r.save_failed} change${r.save_failed === 1 ? "" : "s"} couldn't be saved ` +
               "on this board — kept; press Push again.");
  }
  let msg = parts.join(" ") ||
    "Nothing pushed — none of the waiting changes fits a card in the cloud tracker any more.";
  if (r.unresolved) {
    msg += ` (${r.unresolved} couldn't be matched to a current row and were kept for a later push.)`;
  }
  if (r.left) {
    msg += ` ${r.left} more ${r.left === 1 ? "is" : "are"} left for the next Push: ` +
           "one Push can only carry so many.";
  }
  // Sent while a run of the group is going, the Edit Tracker waits behind
  // it, where a run started from outside this board cancels it — and this
  // board would keep showing the changes, so only this sentence says.
  if (r.queued_behind) msg += ` ${r.queued_behind}`;
  // Push pulls first, so it can take a card off the board as a Refresh does.
  if (r.taken_off) msg += ` ${r.taken_off}`;
  if (r.warning) msg += ` ${r.warning}`;
  return { text: msg,
           kind: r.save_failed > 0 || r.warning ? "error"
             : r.pushed > 0 || r.saved_locally > 0 ? "ok" : "" };
}

els.pushBtn.addEventListener("click", async () => {
  els.pushBtn.disabled = true;
  showAction("Applying your changes onto the latest cloud tracker and pushing to GitHub…", "");
  try {
    const r = await postAction("/api/push-status");
    await loadJobs();  // the pushed-override overlay keeps the change shown here
    const said = pushDoneText(r);
    showAction(said.text, said.kind);
  } catch (e) {
    showAction(requestFailedText(e), "error");
    // A failed Push may still have changed things: its pull merged the newest
    // artifact, and changes to roles the cloud lacks were saved on this board
    // before the dispatch failed — so the count and pending flags are stale.
    // A Push that never reached the board changed nothing, and its resync
    // will not reach it either.
    await loadJobs().catch(() => {});
  } finally {
    els.pushBtn.disabled = false;
  }
});

// ── browser-agent handoff (batch) ───────────────────────────────────────────
// Builds the work-order server-side, then hands the user a paste-ready kickoff
// prompt — the UI never launches a browser agent (none expose a session API).

const handoffUi = {
  btn: document.getElementById("handoff-btn"),
  panel: document.getElementById("handoff-panel"),
  start: document.getElementById("handoff-start"),
  result: document.getElementById("handoff-result"),
  log: document.getElementById("handoff-log"),
  timer: null,
};

handoffUi.btn.addEventListener("click", () => {
  handoffUi.panel.hidden = !handoffUi.panel.hidden;
});

handoffUi.start.addEventListener("click", async () => {
  // Only a positive integer counts as a limit — "0", "e", or garbage would
  // otherwise coerce to NaN/falsy and silently mean "no limit". This caps each
  // site's session (the server builds one session per site).
  const parsedLimit = parseInt(document.getElementById("handoff-limit").value, 10);
  const limit = Number.isInteger(parsedLimit) && parsedLimit > 0 ? parsedLimit : null;
  const tailor = document.getElementById("handoff-tailor").checked;
  handoffUi.start.disabled = true;
  renderLogTail(handoffUi.log, "");   // clear any prior build's log
  handoffUi.result.innerHTML = `<p class="hint">Building the work-orders${tailor ? " + tailoring resumes (this can take minutes)" : ""}…</p>`;
  try {
    // board omitted → server default "both" = a session per site.
    const resp = await fetch("/api/handoff/build", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ limit, tailor }),
    });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.detail || `build failed (${resp.status})`);
    pollHandoffBuild(body.job_id);
  } catch (e) {
    handoffUi.result.innerHTML = `<p class="hint" style="color:var(--bad)">${escapeHtml(String(e.message || e))}</p>`;
    handoffUi.start.disabled = false;
  }
});

async function pollHandoffBuild(jobId) {
  clearTimeout(handoffUi.timer);
  let resp;
  try {
    resp = await fetch(`/api/handoff/build-status/${jobId}`);
  } catch {
    handoffUi.timer = setTimeout(() => pollHandoffBuild(jobId), 3000);  // network blip
    return;
  }
  const t = await resp.json().catch(() => ({}));
  renderLogTail(handoffUi.log, t.log_tail || "");
  if (resp.ok && t.status === "running") {
    handoffUi.timer = setTimeout(() => pollHandoffBuild(jobId), 1500);
    return;
  }
  // Terminal — including a 404/unknown status (e.g. the server restarted and
  // forgot the task): without this branch the poller would retry a permanent
  // 404 forever and wedge the Start button.
  handoffUi.start.disabled = false;
  if (!resp.ok || t.status !== "done") {
    const msg = t.error || t.detail || "build failed — check the server log";
    handoffUi.result.innerHTML = `<p class="hint" style="color:var(--bad)">${escapeHtml(msg)}</p>`;
    return;
  }
  const r = t.result;
  const sessions = r.sessions || [];
  if (!sessions.length) {
    handoffUi.result.innerHTML =
      `<p class="hint">No roles for an agent. The ones on LinkedIn or Indeed, or whose form checks for bots, are yours to send, with 📋 Apply kit on each card. Every other evaluated role is already handled, or left out for a reason given in the log above.</p>`;
    return;
  }
  // One paste-ready kickoff per site session — the agent works one site at a time.
  // Two counts, because they are two kinds of work: `fresh` roles the agent has
  // never touched, and `to finish` — forms it already filled and stopped before
  // Submit, which come back at the top of every work-order until the person
  // clicks Submit and records `applied`. One combined number would hide the
  // half that is waiting on the person rather than on the agent.
  const ready = r.total_ready || 0;
  const readyPart = ready
    ? ` + <b>${ready}</b> to finish` : "";
  handoffUi.result.innerHTML =
    `<p><b>${r.total_fresh}</b> fresh role${r.total_fresh === 1 ? "" : "s"}${readyPart} across
      <b>${sessions.length}</b> site session${sessions.length === 1 ? "" : "s"} —
      copy each into your browser agent:</p>` +
    sessions.map((s, i) =>
      `<div class="skill-choice">
         <button id="handoff-copy-kickoff-${i}">Copy ${escapeHtml(s.label)} kickoff</button>
         <span class="hint"> ${s.fresh} role${s.fresh === 1 ? "" : "s"}${s.ready ? ` + ${s.ready} to finish` : ""} → <code>${escapeHtml(s.work_order)}</code></span>
       </div>`).join("");
  sessions.forEach((s, i) =>
    wireCopy(`handoff-copy-kickoff-${i}`, s.kickoff,
             (btn) => { btn.textContent = `Copied ${s.label} — paste it into your browser agent`; }));
}

// ── career-ops skills ──────────────────────────────────────────────────────

// Wire a copy-to-clipboard button. `onOk` gets the button on success; the
// default failure path tells the user to copy manually (clipboard access can
// be denied). One helper so the three copy sites can't drift.
function wireCopy(btnId, text, onOk, onFail) {
  const btn = document.getElementById(btnId);
  if (!btn) return;
  btn.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(text); onOk(btn); }
    catch { (onFail || ((b) => { b.textContent = "Couldn't copy — select it and copy manually"; }))(btn); }
  });
}

const skillActions = document.getElementById("skill-actions");
const skillPanel = document.getElementById("skill-panel");
let CAPS = { cli: { available: false }, api: { available: false }, terminal: { available: false }, default_path: "ask", skills: [] };
let currentSkill = null;  // last skill run; used by Run-in-terminal's relaunch.

async function loadCaps() {
  try {
    const resp = await fetch("/api/capabilities");
    // An error's JSON body ({detail}) is not capabilities: adopted, it would
    // blank every field the defaults below fill (cli, api, skills…).
    if (!resp.ok) throw new Error(`capabilities: ${resp.status}`);
    CAPS = await resp.json();
    // Merged, finite numbers only: a partial payload must not blank a line.
    for (const [k, v] of Object.entries(CAPS.score_lines || {})) {
      if (Number.isFinite(v)) SCORE_LINES[k] = v;
    }
    if (Array.isArray(CAPS.states) && CAPS.states.length) {
      STATES = CAPS.states;
      buildStatusOptions();
    }
    applyMode();                     // before the list is drawn, which goes by it
    render();
  } catch { /* leave defaults; buttons explain the no-capability case */ }
  applyKitFeature();
  applyApplicationFeature();
  applyAutoFeature();
  applyPrepFeature();
  renderSkillActions();
}

// A hosted board (mode.kind "owner" or "lan") names the controls that cannot
// work there by design, and they go rather than answer a click with a 403.
// A class, not the `hidden` attribute: updatePushButton and the template-update
// check set `.hidden` on their buttons whenever they run, so an attribute would
// come back with the next pending count. Only this function adds the class and
// nothing removes it (tests/test_app_static_mode.py). Local and admin views, a
// server too old to send `mode` (a page reloaded after ⬆ Update, before the
// restart) and a capabilities request that failed hide nothing: the page as it
// was. That is deliberate rather than fail-closed: starting the controls hidden
// would take a local user's working controls away whenever this answer is late
// or missing, while a hosted caller's click is refused by the server's guard
// either way.
const MODE_OFF = "mode-off";
// A panel opened by a hidden toggle goes with it: the resume-polling at boot
// opens the run-local panel by itself when a run is in flight, and the kit's
// line saying why it can't be built is shown whenever a report opens.
const MODE_COMPANIONS = { "run-local-btn": ["local-run-panel"], "handoff-btn": ["handoff-panel"], "kit-btn": ["kit-panel", "kit-unavailable"], "prep-btn": ["prep-bar", "prep-panel"], "application-btn": ["application-panel"] };

function applyMode() {
  const mode = CAPS.mode || {};
  if (!mode.kind || mode.kind === "local" || mode.kind === "admin") return;
  for (const id of Array.isArray(mode.hide) ? mode.hide : []) {
    for (const target of [id, ...(MODE_COMPANIONS[id] || [])]) {
      const el = document.getElementById(target);
      if (el) el.classList.add(MODE_OFF);
    }
  }
}

function hostedMode() {
  const kind = (CAPS.mode || {}).kind;
  return kind === "owner" || kind === "lan";
}

// One button per skill in the report header, plus the browser-agent hand-off
// (which needs no CLI/API capability — it just builds a paste-ready prompt).
function renderSkillActions() {
  skillActions.innerHTML = "";
  for (const skill of CAPS.skills || []) {
    const btn = document.createElement("button");
    btn.textContent = skill.label;
    btn.title = `Run "${skill.label}" for this role`;
    btn.addEventListener("click", () => startSkill(skill));
    skillActions.appendChild(btn);
  }
  const handoffBtn = document.createElement("button");
  handoffBtn.textContent = "🤝 Hand off";
  handoffBtn.title = "Copy a paste-ready prompt handing this role to your browser agent";
  handoffBtn.addEventListener("click", handoffRolePrompt);
  skillActions.appendChild(handoffBtn);
}

async function handoffRolePrompt() {
  if (!selectedJob) return;
  showSkill("Building the hand-off prompt…", "");
  try {
    // With the row's identity, as a status write sends it: the prompt names
    // this posting's kit files, and the number alone may be another row's now.
    const query = new URLSearchParams(rowIdentity(selectedJob));
    const resp = await fetch(
      `/api/handoff/role-prompt/${encodeURIComponent(String(selectedJob.num))}?${query}`);
    const body = await resp.json().catch(() => ({}));
    // 409: the board changed under this tab, and the sentence says it reloaded.
    if (resp.status === 409) await loadJobs().catch(() => {});
    if (!resp.ok) throw new Error(body.detail || `hand-off failed (${resp.status})`);
    skillPanel.hidden = false;
    skillPanel.className = "skill-panel";
    skillPanel.innerHTML =
      `<p>Paste this into your browser agent (it applies through your own logged-in browser):</p>
       <pre class="skill-cmd"><code>${escapeHtml(body.prompt)}</code></pre>
       <div class="skill-choice"><button id="handoff-role-copy">Copy prompt</button></div>`;
    wireCopy("handoff-role-copy", body.prompt,
             () => showSkill("Prompt copied.", "ok"),
             () => showSkill("Couldn't copy — select the prompt and copy manually.", "error"));
  } catch (e) {
    showSkill(String(e.message || e), "error");
  }
}

function resetSkillPanel() {
  skillPanel.hidden = true;
  skillPanel.innerHTML = "";
}

// Which paths can run THIS skill: CLI works for all; API only for api-capable
// skills with a key configured.
function pathsFor(skill) {
  return { cli: !!CAPS.cli.available, api: !!(skill.api && CAPS.api.available) };
}

// Decide the path, honoring a set default then availability.
function choosePath(skill) {
  const { cli, api } = pathsFor(skill);
  if (!cli && !api) return "none";
  const def = CAPS.default_path;
  if (def === "cli" && cli) return "cli";
  if (def === "api" && api) return "api";
  if (cli && api) return "choose";   // default is "ask" → let the user pick
  return cli ? "cli" : "api";
}

function startSkill(skill) {
  if (!selectedJob) return;
  const path = choosePath(skill);
  if (path === "none") {
    // Skill is unrunnable: say specifically what's missing for it.
    // The CLI to name is whatever BATCH_CLI resolves to, with its own install
    // line — /api/capabilities carries both from pipeline/agent_cli.py's
    // registry. Naming a hard-coded one told a free-tier user to install the
    // paid one, and to run an install command for a CLI the repo no longer
    // defaults to.
    const cli = CAPS.cli || {};
    const named = cli.label || cli.name || "an agent CLI";
    const how = cli.install_hint ? ` — install it: ${cli.install_hint}` : "";
    const tier = cli.tier_note ? ` (${cli.tier_note})` : "";
    const need = skill.api
      ? `Install ${named}${how} or set an LLM API key (e.g. GEMINI_API_KEY)`
      : `This skill needs an agent CLI (live browser / web search): ${named}${how}${tier}, `
        + "or point BATCH_CLI at one you have";
    showSkill(`Can't run “${skill.label}” yet. ${need}, then reload.`, "error");
    return;
  }
  if (path === "choose") {
    skillPanel.hidden = false;
    skillPanel.className = "skill-panel";
    skillPanel.innerHTML =
      `<p>Run “${escapeHtml(skill.label)}” via:</p>
       <div class="skill-choice">
         <button data-path="api">⚡ API — ${escapeHtml(CAPS.api.provider || "provider")} (bounded, no install)</button>
         <button data-path="cli">⌨ CLI — ${escapeHtml(CAPS.cli.label || CAPS.cli.name)} (interactive, uses your agent)</button>
       </div>`;
    skillPanel.querySelectorAll("button[data-path]").forEach((b) =>
      b.addEventListener("click", () => runSkill(skill, b.dataset.path)));
    return;
  }
  runSkill(skill, path);
}

async function runSkill(skill, path) {
  currentSkill = skill;
  const job = selectedJob;
  showSkill(path === "api" ? `Running “${skill.label}” via the API…` : "Building the CLI command…", "");
  try {
    const resp = await fetch("/api/skills/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ skill: skill.id, num: String(job.num), path }),
    });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.detail || `skill failed (${resp.status})`);
    if (body.path === "cli") renderCliResult(body);
    else renderApiResult(body);
  } catch (e) {
    showSkill(String(e.message || e), "error");
  }
}

function renderApiResult(body) {
  skillPanel.hidden = false;
  skillPanel.className = "skill-panel ok";
  skillPanel.innerHTML =
    `<p>Generated via ${escapeHtml(body.provider)}:</p>
     <a class="skill-download" href="${escapeAttr(body.download_url)}" download>⬇ ${escapeHtml(body.output_file)}</a>`;
}

function renderCliResult(body) {
  skillPanel.hidden = false;
  skillPanel.className = "skill-panel";
  const canLaunch = !!(CAPS.terminal && CAPS.terminal.available);
  const prereqs = body.prereqs || [];
  // Prereq notes render any backtick-wrapped commands as <code> so the user
  // can copy them. The notes themselves are server-controlled strings — never
  // user input — so this rich rendering is safe.
  const prereqHtml = prereqs.length
    ? `<div class="skill-prereqs">
         <strong>One-time setup for this skill:</strong>
         <ul>${prereqs.map((n) => `<li>${renderPrereq(n)}</li>`).join("")}</ul>
       </div>`
    : "";
  skillPanel.innerHTML =
    `${prereqHtml}
     <p>Run this in your terminal (interactive — refines with your agent):</p>
     <pre class="skill-cmd"><code>${escapeHtml(body.command)}</code></pre>
     <div class="skill-choice">
       ${canLaunch ? `<button id="skill-run">▶ Run in terminal</button>` : ""}
       <button id="skill-copy">Copy command</button>
     </div>`;
  wireCopy("skill-copy", body.command,
           () => showSkill("Command copied.", "ok"),
           () => showSkill("Couldn't copy — select the command and copy manually.", "error"));
  if (canLaunch) {
    document.getElementById("skill-run").addEventListener("click", () => runInTerminal(body));
  }
}

async function runInTerminal(cliBody) {
  showSkill("Opening a new terminal…", "");
  try {
    const resp = await fetch("/api/skills/launch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      // selectedJob is the role currently open in the side panel; the server
      // rebuilds the exact same command from {skill, num} so a cross-origin
      // attacker can't smuggle an arbitrary command through this endpoint.
      body: JSON.stringify({ skill: currentSkill.id, num: String(selectedJob.num) }),
    });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(body.detail || `launch failed (${resp.status})`);
    showSkill("Terminal opened — the agent is running in the new window.", "ok");
  } catch (e) {
    showSkill(String(e.message || e), "error");
  }
}

function showSkill(text, kind) {
  skillPanel.hidden = false;
  skillPanel.className = "skill-panel" + (kind ? " " + kind : "");
  skillPanel.innerHTML = `<p>${escapeHtml(text)}</p>`;
}

// Prereq notes are server-controlled strings; we escape them, then promote
// backtick-fenced spans to <code> so commands are visually distinct (and
// easy to spot-copy).
function renderPrereq(note) {
  return escapeHtml(note).replace(/`([^`]+)`/g, "<code>$1</code>");
}

// ── Apply kit ────────────────────────────────────────────────────────────────
// One role's kit (pipeline/apply_kit.py decides what it holds): the posting, a
// résumé — tailored to the role, or the person's own labelled as not — a cover
// letter, the standing answers, and the out-of-area warning. The person applies
// by hand with it and then marks the row Applied, the board's ordinary status
// write. Built on the server (POST /api/kit/build), watched through
// /api/tasks/{id}, and read back from /api/kit/{num}, whose `building` names a
// build still running, so a reloaded page finds its build again. The button sits
// outside #skill-actions, which every caller but the person at this machine
// loses: a hosted board's owner builds kits too. The letter, the answers, the
// role and every note come from a model, a tracker cell or the server, so all
// of it goes in as text (kitEl, textContent) and none of it through innerHTML.

const kitUi = {
  btn: document.getElementById("kit-btn"),
  panel: document.getElementById("kit-panel"),
  unavailable: document.getElementById("kit-unavailable"),
  // Kept across re-renders of the panel, so a build's progress and the last
  // thing said survive the kit being read again.
  progress: kitEl("div", "kit-progress"),
  msg: kitEl("p", "kit-msg"),
  job: null,        // the row the panel shows
  state: null,      // the kit as the server last described it
  view: 0,          // bumped when the panel is reset, so an older view's watch stops
  watching: null,   // the build this view is watching
  starting: false,  // a build request is out
  buttons: [],      // the panel's build buttons, off while either of those is
  undo: null,       // the status the row had before Applied or Skip was pressed here
};
const KIT_BTN_TITLE = kitUi.btn.title;
// A build is up to three AI calls — the résumé, a second when the first comes
// out longer than a page (resume_content's trim round), and the letter — each
// of which the server keeps retrying for up to LLM_JOB_BUDGET (ten minutes)
// plus the call in flight (LLM_TIMEOUT), and then the PDF renders: about forty
// minutes at worst. The watch runs longer, so a build that will finish is not
// abandoned (a test holds it to those numbers).
const KIT_WATCH_MS = 45 * 60 * 1000;
const KIT_TAILOR_CONFIRM = "Tailor your résumé and write a cover letter for this role anyway? This uses your AI key.";

// An element with its text set as text — never as markup.
function kitEl(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text) el.textContent = text;
  return el;
}

// The row's identity as the board shows it, which a kit request sends with the
// row's number exactly as a status write does (changeStatus): a tab left open
// across a Refresh holds numbers the Refresh gave to other rows, and the
// server answers 409 rather than build — and pay for — a stranger's kit.
function rowIdentity(job) {
  return { company: job.company || "", role: job.role || "",
           url: job.posting_url || "", req: job.req_id || "" };
}

// The row a pane showed, found on the reloaded board by what it is rather than
// by its number, which a Refresh may have given to another row; or null.
function sameRowNow(job) {
  const want = JSON.stringify(rowIdentity(job));
  return JOBS.find((j) => JSON.stringify(rowIdentity(j)) === want) || null;
}

// The kit's readiness as the server reports it (features.kit), or null.
function kitFeature() {
  const f = CAPS.features && CAPS.features.kit;
  return f && typeof f === "object" ? f : null;
}

// Whether the server says a kit that spends can't be built here (features.kit).
// Only building is blocked: a kit already built is still opened and read, and a
// build that calls no AI (a held-back role's own résumé and answers) still runs.
function kitBlocked(f) {
  return Boolean(f && f.available === false);
}

function kitBlockedSentence(f) {
  if (f && f.message) return f.message;
  return setupCanFix(f) ? "An apply kit can't be built yet — finish ⚙ Setup first."
    : "An apply kit can't be built on this server yet. Ask whoever runs this server.";
}

function kitSetupLink() {
  const link = kitEl("a", "kit-setup-link", "→ ⚙ Setup");
  link.href = "/onboard";
  return link;
}

// The 📋 button as the server's readiness has it. It stays enabled whenever
// the server has kit routes: a kit already built is read through GET
// /api/kit/{num}, which no gap stops, and only the panel's build buttons that
// would spend are disabled (applyKitButtons). When a kit can't be built here
// the reason is shown under the report's header, so it is seen before the
// panel is opened. A server whose features name no kit has no kit routes (a
// page reloaded after ⬆ Update, before the restart), so the button goes; one
// that sent no features at all (an older server, a failed ask) keeps it, and
// its refusal says why.
function applyKitFeature() {
  const f = kitFeature();
  kitUi.btn.hidden = Boolean(CAPS.features && typeof CAPS.features === "object" && !f);
  const blocked = kitBlocked(f);
  kitUi.btn.disabled = false;
  kitUi.btn.title = KIT_BTN_TITLE;
  kitUi.unavailable.textContent = "";
  kitUi.unavailable.hidden = !blocked || kitUi.btn.hidden;
  if (!blocked) return;
  kitUi.unavailable.appendChild(kitEl("span", "", `📋 Apply kit: ${kitBlockedSentence(f)}`));
  if (setupCanFix(f)) kitUi.unavailable.appendChild(kitSetupLink());
}

async function refreshKitFeature() {
  if (await askFeatures()) applyKitFeature();
}

class KitUnreached extends Error {}

// fetch for a kit request: one that got no answer from the board throws a
// KitUnreached carrying the sentence to show. Behind the sign-in proxy an
// expired session is sent to sign in — a redirect fetch follows (the answer is
// then a sign-in page, `redirected`: SIGNED_OUT) or one it cannot (it throws)
// — and neither is an answer about the kit. A fetch that throws is said as
// every button a hosted board shows says it (requestFailedText).
async function kitFetch(url, options) {
  let resp;
  try {
    resp = await fetch(url, options);
  } catch (e) {
    throw new KitUnreached(requestFailedText(e,
      "Couldn't reach the server — check that it's still running, then reload this page."));
  }
  if (resp.redirected) throw new KitUnreached(SIGNED_OUT);
  return resp;
}

// A refused kit request's sentence: the server's own, else — a proxy's page,
// a crash — a plain one saying who can do something about it.
function kitRefusal(resp, body) {
  if (body && typeof body.detail === "string" && body.detail) return body.detail;
  return hostedMode()
    ? `The board couldn't do that just now (error ${resp.status}) — try again in a minute, `
      + "and if it keeps happening, ask whoever runs this server."
    : `The server couldn't do that (error ${resp.status}) — the terminal running the UI says why.`;
}

// After a refused request from the report pane (the kit's, interview prep's).
// A 409 is the board having changed under this tab — the server's sentence
// says it has been reloaded, so it is — or work already running, where the
// reload changes nothing anyone sees. Either way the pane then follows its row
// by what it is; when the row is gone the pane closes and the sentence moves to
// the header, where it stays readable. `ui`: current() — whether the view that
// asked is still the one shown; adopt(row) — the row, found again; say(text,
// kind) — where the sentence goes.
async function followRefusal(resp, body, ui) {
  const sentence = kitRefusal(resp, body);
  if (resp.status !== 409) {
    ui.say(sentence, "error");
    return;
  }
  await loadJobs().catch(() => {});
  if (!ui.current()) return;
  const row = selectedJob ? sameRowNow(selectedJob) : null;
  if (!row) {
    closeReportPane();
    showAction(sentence, "error");
    return;
  }
  selectedJob = row;
  ui.adopt(row);
  ui.say(sentence, "error");
}

async function kitRefused(resp, body, view) {
  await followRefusal(resp, body, { current: () => view === kitUi.view,
                                    adopt: (row) => { kitUi.job = row; }, say: showKitMessage });
}

function showKitMessage(text, kind) {
  kitUi.msg.textContent = text || "";
  kitUi.msg.className = "kit-msg" + (kind ? " " + kind : "");
  kitUi.msg.hidden = !text;
}

// How often a background task is asked about, and how many asks in a row that
// get no answer stop the watch, as Add-Job's does (a blip is not the end; a
// stopped server or an expired sign-in is).
const TASK_POLL_MS = 3000;
const TASK_POLL_MISSES = 4;

// Watch one background task (GET /api/tasks/{id}: a kit build, interview prep)
// every few seconds until it is done, fails, or can't be followed. A chain of
// timeouts rather than an interval, so a slow answer cannot overlap the next
// ask. `opts`: current() — false once the view that started it moved on (the
// task goes on without it, and the watch just stops); progress(task); done(
// result); failed(error); stop(sentence, kind, why) — the watch ended without
// an outcome, `why` one of signedOut, unreachable, lostTrack, refused,
// deadline; `said` — the sentence for each of those but refused, which is the
// server's own; watchMs — how long before it gives up.
function watchTask(taskId, opts) {
  const deadline = Date.now() + opts.watchMs;
  let misses = 0;
  const end = (why, kind) => opts.stop(opts.said[why], kind, why);
  const tick = async () => {
    if (!opts.current()) return;
    let resp = null;
    let body = {};
    try {
      resp = await fetch(`/api/tasks/${encodeURIComponent(taskId)}`);
      body = (await resp.json().catch(() => null)) || {};
    } catch (_) { /* no answer — counted below */ }
    if (!opts.current()) return;
    // A redirect is the sign-in proxy's, whose page is no answer about the task.
    if (resp && resp.redirected) {
      end("signedOut", "warn");
      return;
    }
    misses = resp ? 0 : misses + 1;
    if (misses >= TASK_POLL_MISSES) {
      end("unreachable", "warn");
      return;
    }
    // An unknown id stays unknown (the server restarted, or forgot the task).
    if (resp && resp.status === 404) {
      end("lostTrack", "warn");
      return;
    }
    if (resp && resp.ok && body.status === "done") {
      await opts.done(body.result || {});
      return;
    }
    if (resp && resp.ok && body.status === "error") {
      await opts.failed(body.error || "");
      return;
    }
    // A refusal (403) will not change by asking again; a gateway's 5xx while
    // the board restarts is an answer, and keeps the watch going.
    if (resp && !resp.ok && resp.status < 500) {
      opts.stop(kitRefusal(resp, body), "error", "refused");
      return;
    }
    if (resp && resp.ok) opts.progress(body);
    if (Date.now() >= deadline) {
      end("deadline", "warn");
      return;
    }
    setTimeout(tick, TASK_POLL_MS);
  };
  tick();
}

// "45 s", "2 min 05 s".
function kitElapsed(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  return s < 60 ? `${s} s` : `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, "0")} s`;
}

// A running task's steps (the server's names for them, in order: each one
// reached is done but the last) and how long it has run, in `box`, the time
// said by `took(elapsed)`; null puts it away. The kit's and interview prep's.
function showTaskProgress(box, task, took) {
  box.textContent = "";
  box.hidden = !task;
  if (!task) return;
  const steps = Array.isArray(task.steps) ? task.steps : [];
  steps.forEach((label, i) => {
    const current = i === steps.length - 1;
    box.appendChild(kitEl("div", current ? "kit-step current" : "kit-step done",
                          current ? `⏳ ${label}…` : `✓ ${label}`));
  });
  if (!steps.length) box.appendChild(kitEl("div", "kit-step current", "⏳ Starting…"));
  box.appendChild(kitEl("div", "hint", took(kitElapsed(task.elapsed))));
}

function showKitProgress(task) {
  showTaskProgress(kitUi.progress, task,
                   (t) => `Building for ${t} — a kit usually takes a minute or two.`);
}

// The build buttons are off while a build request is out or a build runs; and
// one that would spend (kitSpends, set by kitActions) is off whenever the
// server says a kit can't be built — the server refuses exactly those.
function applyKitButtons() {
  const f = (kitUi.state && kitUi.state.feature) || kitFeature();
  const busy = Boolean(kitUi.starting || kitUi.watching);
  for (const b of kitUi.buttons) b.disabled = busy || (kitBlocked(f) && b.kitSpends !== false);
}

// Put the panel away and forget its view: a watch still running for it stops
// at its next tick, while the build itself goes on, and is found again through
// the kit's `building` the next time the kit is opened.
function resetKit() {
  kitUi.view += 1;
  kitUi.job = null;
  kitUi.state = null;
  kitUi.watching = null;
  kitUi.starting = false;
  kitUi.buttons = [];
  kitUi.undo = null;
  kitUi.panel.hidden = true;
  kitUi.panel.textContent = "";
  showKitProgress(null);
  showKitMessage("", "");
}

async function openKit(job) {
  resetApplication();
  resetKit();
  const view = kitUi.view;
  kitUi.job = job;
  kitUi.panel.hidden = false;
  kitUi.panel.appendChild(kitUi.msg);
  showKitMessage("Opening the kit…", "");
  if (await loadKit(job, view)) showKitMessage("", "");
}

// Read the kit (GET /api/kit/{num}) and show it: the kit, or null when it
// could not be read, which is said in the panel. A build the server says is
// still running for it is watched — how a reloaded page finds its build.
async function loadKit(job, view) {
  let resp;
  let body;
  try {
    const query = new URLSearchParams(rowIdentity(job));
    resp = await kitFetch(`/api/kit/${encodeURIComponent(String(job.num))}?${query}`);
    body = (await resp.json().catch(() => null)) || {};
  } catch (e) {
    if (view === kitUi.view) showKitMessage(String(e.message || e), "error");
    return null;
  }
  if (view !== kitUi.view) return null;
  if (!resp.ok) {
    await kitRefused(resp, body, view);
    return null;
  }
  renderKit(body);
  if (body.building && body.building !== kitUi.watching) watchKitBuild(job, body.building, view);
  return body;
}

// Ask the server to build this view's kit, then watch the build. A request for
// a kit already building (a second tab) is answered with that build's id, so it
// is watched rather than started twice.
async function startKitBuild(opts) {
  const job = kitUi.job;
  const view = kitUi.view;
  if (!job || kitUi.starting || kitUi.watching) return;
  kitUi.starting = true;
  applyKitButtons();
  showKitMessage("Starting the build…", "");
  let resp;
  let body;
  try {
    resp = await kitFetch("/api/kit/build", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ num: String(job.num), ...rowIdentity(job),
                             force_resume: Boolean(opts.force), force_cover: Boolean(opts.force),
                             tailor_below_line: Boolean(opts.tailorBelowLine) }),
    });
    body = (await resp.json().catch(() => null)) || {};
  } catch (e) {
    if (view !== kitUi.view) return;
    kitUi.starting = false;
    applyKitButtons();
    showKitMessage(String(e.message || e), "error");
    return;
  }
  if (view !== kitUi.view) return;
  kitUi.starting = false;
  if (!resp.ok || !body.task_id) {
    applyKitButtons();
    await kitRefused(resp, body, view);
    return;
  }
  showKitMessage("", "");
  watchKitBuild(job, body.task_id, view);
}

// Watch one build — its steps and how long it has run — until it is done (the
// kit is read again and shown), fails (its sentence, and what it did make), or
// can't be followed (watchTask).
function watchKitBuild(job, taskId, view) {
  kitUi.watching = taskId;
  applyKitButtons();
  showKitProgress({ steps: [], elapsed: 0 });
  const stop = (text, kind) => {
    kitUi.watching = null;
    showKitProgress(null);
    applyKitButtons();
    showKitMessage(text, kind);
  };
  const keeps = `${SIGNED_OUT} Your kit keeps building, and will be here when you open it again.`;
  watchTask(taskId, {
    watchMs: KIT_WATCH_MS,
    current: () => view === kitUi.view,   // the panel moved on; the build goes on without it
    progress: showKitProgress,
    done: (result) => finishKitBuild(job, view, result),
    failed: async (error) => {
      stop(error || "The kit couldn't be built.", "error");
      await loadKit(job, view);
    },
    stop,
    said: {
      signedOut: keeps,
      unreachable: hostedMode() ? keeps
        : "Lost contact with the server — check that it's still running, then reload the page "
          + "to see the kit.",
      lostTrack: "Lost track of this build — the server may have restarted. Reload the page to "
        + "see what the kit holds.",
      deadline: "This build is taking far longer than it should, so the page stopped watching "
        + "it. Open the kit again in a few minutes to see what it holds.",
    },
  });
}

// A finished build: read the kit again and say how it went. What a step could
// not do is mostly said beside the part it is about already (the résumé, the
// letter), so only the rest is said here. Two notes are no shortfall: the
// line's own (a held-back role's kit without tailoring is the kit asked for)
// and the description's (a part written from the evaluation alone is still
// made; the note is shown below the letter). A build that stopped before it
// saved anything (no profile) says why, and nothing about a kit.
async function finishKitBuild(job, view, result) {
  kitUi.watching = null;
  showKitProgress(null);
  applyKitButtons();
  const state = await loadKit(job, view);
  if (!state || view !== kitUi.view) return;
  const all = (Array.isArray(result.notes) ? result.notes : []).filter((n) => n);
  if (result.built === false) {
    showKitMessage(all.join(" ") || "The kit couldn't be built.", "warn");
    return;
  }
  const notes = all.filter((n) => n !== state.line_note && n !== state.jd_note);
  if (!notes.length) {
    showKitMessage("The kit is ready.", "ok");
    return;
  }
  const shown = new Set([(state.resume || {}).note, (state.cover || {}).note,
                         state.jd_note, state.answers_note]);
  const unsaid = notes.filter((n) => !shown.has(n));
  showKitMessage(unsaid.length ? `The kit is built, but: ${unsaid.join(" ")}`
    : "The kit is built — the notes below say what it couldn't include.", "warn");
}

function renderKit(state) {
  const panel = kitUi.panel;
  kitUi.state = state;
  panel.textContent = "";
  kitUi.buttons = [];
  panel.appendChild(kitHead(state));
  for (const part of kitFacts(state)) panel.appendChild(part);
  panel.appendChild(kitActions(state));
  panel.appendChild(kitUi.progress);
  panel.appendChild(kitUi.msg);
  for (const part of kitSections(state)) panel.appendChild(part);
  applyKitButtons();
}

function kitHead(state) {
  const head = kitEl("div", "kit-head");
  head.appendChild(kitEl("strong", "", "📋 Apply kit"));
  const when = String(state.built_at || "").replace("T", " ").slice(0, 16);
  head.appendChild(kitEl("span", "hint",
    state.built ? (when ? `Built ${when}` : "Built") : "Not built yet"));
  return head;
}

// What helps decide before anything is built or opened: the role, its score and
// verdict, the pay, why it fits and the biggest concern, all from its
// evaluation (report_facts), under a warning when the employer isn't known or
// the work is outside the person's area. Each line only when there is one.
function kitFacts(state) {
  const parts = [];
  if (state.ask_first) parts.push(kitEl("p", "kit-warn", `⚠ ${state.ask_first}`));
  if (state.area) {
    parts.push(kitEl("p", "kit-warn",
      `⚠ Out of your search area: ${state.area}. Check you can work there before you apply.`));
  }
  const f = state.facts && typeof state.facts === "object" ? state.facts : {};
  const box = kitEl("div", "kit-facts");
  box.appendChild(kitEl("strong", "kit-role", [state.role, state.company].filter(Boolean).join(" · ")));
  const top = kitEl("div", "kit-row");
  if (typeof state.score === "number") {
    top.appendChild(kitEl("span", `score-pill ${scoreClass(state.score)}`, state.score.toFixed(1)));
  }
  if (f.decision) top.appendChild(kitEl("span", "", f.decision));
  box.appendChild(top);
  const fact = (label, value) => {
    const line = kitEl("div", "kit-fact");
    line.appendChild(kitEl("h4", "", label));
    line.appendChild(value);
    box.appendChild(line);
  };
  if (f.pay) fact("Pay", kitEl("p", "", f.pay));
  const fits = (Array.isArray(f.fits) ? f.fits : []).filter(Boolean);
  if (fits.length) {
    const list = kitEl("ul", "");
    for (const why of fits) list.appendChild(kitEl("li", "", why));
    fact("Why it fits", list);
  }
  if (f.concern) {
    fact(f.blocker ? "What rules it out, or may" : "Biggest concern",
         kitEl("p", f.blocker ? "kit-blocked" : "", f.concern));
  }
  parts.push(box);
  return parts;
}

// What can be built from here, and what it costs. The tailoring line holds back
// a role scored below it, or one the evaluation decided to Skip: its kit holds
// the person's own résumé and no letter until they ask for both anyway
// (tailor_below_line). Once built, a kit missing a part it should hold (one the
// AI could not make, a résumé the server had no LibreOffice for) or holding one
// out of date gets ONE build button, which makes only those parts — what the
// kit's own notes mean by "build the kit again", so following them never pays
// again for the part that worked or replaces a letter already copied. Only a
// kit whose parts are all current gets Build again, which makes both afresh
// (force) after a confirm — on a held-back role only once the person has asked
// anyway, since otherwise it would make nothing new. When the server says a kit
// can't be built here, the buttons that would spend are off and the reason is
// said; a held-back role's first build spends nothing and stays on.
function kitActions(state) {
  const box = kitEl("div", "kit-actions");
  const f = state.feature && typeof state.feature === "object" ? state.feature : kitFeature();
  const blocked = kitBlocked(f);
  const tailors = !f || f.tailors !== false;
  const heldBack = Boolean(state.below_line || state.skip_decided);
  const resume = (state.resume || {}).state;
  const cover = (state.cover || {}).state;
  const askedAnyway = heldBack && (["tailored", "stale"].includes(resume)
                                   || ["ready", "stale"].includes(cover));
  // What a build without force would make (apply_kit.build): every part not
  // current. A résumé the server can't make is no shortfall a build could fix.
  const asks = (state.questions || {}).state;
  const missing = (tailors && !["tailored", "stale"].includes(resume))
    || !["ready", "stale"].includes(cover) || asks === "none";
  const stale = (tailors && resume === "stale") || cover === "stale" || asks === "stale";
  const row = kitEl("div", "kit-row");
  // `spends`: whether the build it asks for calls the AI (apply_kit.would_spend),
  // which is what a blocked server refuses.
  const button = (label, primary, onClick, spends = true) => {
    const b = kitEl("button", primary ? "primary" : "", label);
    b.type = "button";
    b.kitSpends = spends;
    b.addEventListener("click", onClick);
    kitUi.buttons.push(b);
    row.appendChild(b);
  };
  // A held-back role's Tailor anyway (below) already builds what is missing.
  const finishing = state.built && (!heldBack || askedAnyway) && (missing || stale)
    && !state.tailor_anyway;
  if (!state.built) {
    button("Build kit", true, () => startKitBuild({}), !heldBack);
  } else if (finishing) {
    button(missing ? "↻ Build what's missing" : "↻ Bring it up to date", true,
           () => startKitBuild({ tailorBelowLine: askedAnyway }));
  } else if (!heldBack || askedAnyway) {
    button("↻ Build again", false, () => {
      if (!confirm(tailors
        ? "Build this kit again? Your résumé is tailored, the cover letter written and answers drafted afresh, which uses your AI key. Answers you approved are kept."
        : "Build this kit again? The cover letter is written and answers drafted afresh, which uses your AI key. Answers you approved are kept.")) return;
      startKitBuild({ force: true, tailorBelowLine: askedAnyway });
    });
  }
  if (state.tailor_anyway) {
    button("Tailor anyway", false, () => {
      if (confirm(KIT_TAILOR_CONFIRM)) startKitBuild({ tailorBelowLine: true });
    });
  }
  if (kitUi.buttons.length) box.appendChild(row);
  if (state.line_note) box.appendChild(kitEl("p", "hint", state.line_note));
  if (blocked) {
    const why = kitEl("p", "kit-blocked", kitBlockedSentence(f));
    if (setupCanFix(f)) why.appendChild(kitSetupLink());
    box.appendChild(why);
  }
  // What a build here does and costs; one that would spend, on a server that
  // can't, is said by the sentence above instead.
  if (!state.built && heldBack) {
    box.appendChild(kitEl("p", "hint",
      "Building gathers the posting, your own résumé and your answers for this role. It doesn't use your AI key."));
  } else if (finishing && !blocked) {
    box.appendChild(kitEl("p", "hint",
      "This builds only the parts the kit is missing or has out of date, and keeps the rest. It uses your AI key."));
  } else if (!state.built && !blocked) {
    box.appendChild(kitEl("p", "hint", tailors
      ? "Building tailors your résumé to this role, writes a cover letter and drafts answers to the form's questions. It uses your AI key and takes a few minutes."
      : "Building writes a cover letter for this role and drafts answers to the form's questions. It uses your AI key and takes a minute or two."));
    // What this server can't make, said before anything is built: without it,
    // "Build the kit to tailor a résumé" would promise a résumé it won't get.
    for (const gap of Array.isArray(f && f.missing) ? f.missing : []) {
      if (gap && typeof gap === "object" && gap.blocks === false && gap.message) {
        box.appendChild(kitEl("p", "hint", gap.message));
      }
    }
  }
  return box;
}

// A link the kit offers to open: http(s) only, since a posting's link is read
// out of a tracker cell a model wrote.
function httpUrl(text) {
  try {
    const u = new URL(String(text || ""));
    return u.protocol === "http:" || u.protocol === "https:" ? u.href : null;
  } catch { return null; }
}

// A download the server offers (/api/kit/file/<key>/<kind>, an attachment it
// names itself), or null when it offers none.
function kitDownload(url, label) {
  if (typeof url !== "string" || !url.startsWith("/api/kit/file/")) return null;
  const a = kitEl("a", "kit-download", label);
  a.href = url;
  a.setAttribute("download", "");
  return a;
}

function kitCopyButton(label, text) {
  const b = kitEl("button", "", label);
  b.type = "button";
  b.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(text);
      b.textContent = "Copied ✓";
    } catch {
      b.textContent = "Couldn't copy — select it and copy it by hand";
    }
  });
  return b;
}

function kitSection(title) {
  const section = kitEl("section", "kit-section");
  section.appendChild(kitEl("h4", "", title));
  return section;
}

function kitSections(state) {
  const parts = [];

  // The employer's own posting first when it is certainly this job
  // (employer_posting), then the one the role was found under.
  const posting = kitSection("Where to apply");
  const employer = state.employer && typeof state.employer === "object" ? state.employer : {};
  const link = (url, label, className) => {
    const a = kitEl("a", className, label);
    a.href = url;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    posting.appendChild(a);
  };
  if (employer.closed) {
    posting.appendChild(kitEl("p", "kit-warn",
      `⚠ The employer's own site said this job is closed${employer.checked ? ` on ${employer.checked}` : ""}.`));
  }
  const own = httpUrl(employer.url);
  if (own) link(own, "Apply on the employer's own site ↗", "kit-go");
  const href = httpUrl(state.posting_url);
  if (href) {
    link(href, "Open the posting ↗", own ? "" : "kit-go");
    if (employer.note) posting.appendChild(kitEl("p", "hint", employer.note));
  } else {
    posting.appendChild(kitEl("span", "hint",
      "This role's posting link isn't a web address, so it can't be opened from here."));
  }
  if (state.easy_apply) posting.appendChild(kitEl("span", "kit-tag", "Easy Apply"));
  parts.push(posting);

  const r = state.resume || {};
  const resume = kitSection("Résumé");
  const resumeRow = kitEl("div", "kit-row");
  resumeRow.appendChild(kitEl("span", r.state === "tailored" ? "kit-good" : "", r.label || "Résumé"));
  const resumeLink = kitDownload(r.url, "⬇ Download");
  if (resumeLink) resumeRow.appendChild(resumeLink);
  resume.appendChild(resumeRow);
  if (r.note) resume.appendChild(kitEl("p", "hint", r.note));
  parts.push(resume);

  const c = state.cover || {};
  const cover = kitSection("Cover letter");
  if (c.text) {
    const coverRow = kitEl("div", "kit-row");
    coverRow.appendChild(kitCopyButton("Copy letter", c.text));
    const coverLink = kitDownload(c.url, "⬇ Download (.txt)");
    if (coverLink) coverRow.appendChild(coverLink);
    cover.appendChild(coverRow);
    if (c.note) cover.appendChild(kitEl("p", "hint", c.note));
    cover.appendChild(kitEl("div", "kit-letter", c.text));
  } else {
    cover.appendChild(kitEl("p", "hint", c.note || "There's no cover letter in this kit."));
  }
  parts.push(cover);
  if (state.jd_note) parts.push(kitEl("p", "hint", state.jd_note));

  const questions = kitQuestions(state.questions);
  if (questions) parts.push(questions);

  // Each answer as the profile records it, to copy into a form; then the line
  // that self-identification is the person's own to answer, with nothing to
  // copy, since nothing is stored for it.
  const answers = kitSection("Your standing answers");
  const list = Array.isArray(state.answers) ? state.answers : [];
  for (const answer of list) {
    if (!answer || !answer.value) continue;
    const line = kitEl("div", "kit-answer");
    const text = kitEl("div", "kit-answer-text");
    if (answer.label) text.appendChild(kitEl("strong", "", `${answer.label}: `));
    text.appendChild(kitEl("span", "", answer.value));
    line.appendChild(text);
    line.appendChild(kitCopyButton("Copy", answer.value));
    answers.appendChild(line);
  }
  if (!list.length && state.answers_note) answers.appendChild(kitEl("p", "hint", state.answers_note));
  if (state.self_id_note) answers.appendChild(kitEl("p", "kit-self-id", state.self_id_note));
  parts.push(answers);

  parts.push(kitFinish());
  return parts;
}

// The questions the form asks, in its order, or the ones it is likely to ask
// (form_answers), each with what there is to answer it with. A draft says it is
// not approved until the person taps Approve or saves their own words.
function kitQuestions(questions) {
  const q = questions && typeof questions === "object" ? questions : {};
  const items = Array.isArray(q.items) ? q.items : [];
  if (!items.length && !q.barred && !q.failed) return null;
  const section = kitSection(q.from === "form" ? "Questions on the form" : "Questions it may ask");
  if (q.barred) {
    section.appendChild(kitEl("p", "kit-warn",
      `⚠ It asks applicants not to use AI: “${q.barred}” So no answers were drafted. Check this before you use the cover letter or tailored résumé.`));
  } else if (q.failed) {
    section.appendChild(kitEl("p", "hint",
      "The AI couldn't draft answers this time. Build what's missing again in a minute."));
  }
  if (items.length && q.from !== "form") {
    section.appendChild(kitEl("p", "hint",
      "This form doesn't publish its questions, so these are guesses from the posting."));
  }
  for (const item of items) {
    const box = kitEl("div", "kit-question");
    showKitQuestion(box, item);
    section.appendChild(box);
  }
  return section;
}

function showKitQuestion(box, item) {
  box.textContent = "";
  box.said = kitEl("p", "kit-warn", "");     // why a save was refused
  box.said.hidden = true;
  box.appendChild(box.said);
  const head = kitEl("div", "kit-row");
  head.appendChild(kitEl("strong", "", item.label + (item.required ? " *" : "")));
  if (item.status === "draft") head.appendChild(kitEl("span", "kit-tag kit-unapproved", "Not approved"));
  if (item.status === "approved") head.appendChild(kitEl("span", "kit-tag kit-approved", "✓ Approved"));
  if (item.status === "usual") head.appendChild(kitEl("span", "kit-tag kit-approved", "✓ From My answers"));
  box.appendChild(head);
  if (item.after) box.appendChild(kitEl("p", "hint", `About: ${item.after}`));
  if (item.hint) box.appendChild(kitEl("p", "hint", item.hint));
  if (item.answer) box.appendChild(kitEl("div", "kit-answer-text", item.answer));
  if (item.basis) box.appendChild(kitEl("p", "hint", `From your profile: “${item.basis}”`));
  const note = item.near ? item.near.text || "You can answer this once for every form, in My answers." : item.note;
  if (note) box.appendChild(kitEl("p", "hint", note));
  const row = kitEl("div", "kit-row");
  if (item.answer) row.appendChild(kitCopyButton("Copy", item.answer));
  const button = (label, onClick) => {
    const b = kitEl("button", "", label);
    b.type = "button";
    b.addEventListener("click", onClick);
    row.appendChild(b);
  };
  if (item.status === "draft") button("✓ Approve", () => saveKitAnswer(box, item, item.answer));
  if (["draft", "approved", "blank"].includes(item.status)) {
    button(item.answer ? "✎ Edit" : "✎ Write an answer", () => editKitQuestion(box, item));
  }
  if (row.children.length) box.appendChild(row);
}

// Where a person answers a question: a box, the form's own choices, or a tick for each
// where several may be chosen. Put in `box`; returns how to read what is there.
function kitField(box, item) {
  const options = Array.isArray(item.options) ? item.options : [];
  if (item.kind === "choices" && options.length) {
    const had = String(item.answer || "").split("\n");
    const ticks = options.map((option) => {
      const label = kitEl("label", "kit-tick");
      const tick = kitEl("input", "");
      tick.type = "checkbox";
      tick.checked = had.includes(option);
      label.appendChild(tick);
      label.appendChild(kitEl("span", "", option));
      box.appendChild(label);
      return [tick, option];
    });
    return () => ticks.filter(([tick]) => tick.checked).map(([, option]) => option).join("\n");
  }
  const field = kitEl(options.length ? "select" : "textarea", "kit-field");
  for (const option of options.length ? ["", ...options] : []) {
    const o = kitEl("option", "", option || "Choose…");
    o.value = option;
    field.appendChild(o);
  }
  if (!options.length) field.rows = item.kind === "text" ? 2 : 6;
  field.value = item.answer || "";
  field.setAttribute("aria-label", item.label);
  box.appendChild(field);
  return () => field.value;
}

// The person's own words for one question, or their choice from the form's. Saved
// is approved. Nothing here is checked against the profile: they wrote it.
function editKitQuestion(box, item) {
  showKitQuestion(box, Object.assign({}, item, { answer: "", basis: "", note: "", status: "" }));
  const options = Array.isArray(item.options) ? item.options : [];
  const read = kitField(box, item);
  const row = kitEl("div", "kit-row");
  const button = (label, primary, onClick) => {
    const b = kitEl("button", primary ? "primary" : "", label);
    b.type = "button";
    b.addEventListener("click", onClick);
    row.appendChild(b);
  };
  button("Save as approved", true, () => {
    if (read().trim()) return saveKitAnswer(box, item, read());
    box.said.textContent = options.length ? "Choose an answer first." : "Write an answer first.";
    box.said.hidden = false;
  });
  button("Cancel", false, () => showKitQuestion(box, item));
  if (item.status === "approved") button("Forget it", false, () => saveKitAnswer(box, item, ""));
  box.appendChild(row);
}

async function saveKitAnswer(box, item, answer) {
  const { job, view } = kitUi;
  const say = (text) => {
    box.said.textContent = text;
    box.said.hidden = false;
  };
  let resp, body;
  try {
    resp = await kitFetch("/api/kit/answer", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ num: String(job.num), ...rowIdentity(job),
                             id: item.id, question: item.label, answer }),
    });
    body = await resp.json().catch(() => null);
  } catch (e) {
    say(`Not saved. ${e.message}`);
    return;
  }
  if (view !== kitUi.view) return;
  if (resp.status === 409) {
    await kitRefused(resp, body, view);
    return;
  }
  const now = resp.ok && body && Array.isArray(body.items) && body.items.find((i) => i.id === item.id);
  if (!now) {
    say(`Not saved. ${kitRefusal(resp, body)}`);
    return;
  }
  if (kitUi.state) kitUi.state.questions = body;
  showKitQuestion(box, now);
}

// Applying is the person's, by hand; saying afterwards that they did, or that
// they won't, is the board's ordinary status write (changeStatus), pending until
// Push like a drag. Undo is for a wrong tap: it puts the row back as it was.
const KIT_DONE = {
  Applied: { label: "✓ Mark Applied", done: "Marked Applied ✓", said: "Marked Applied.",
             failed: "Not marked Applied" },
  SKIP: { label: "✕ Skip this role", done: "Skipped ✓", said: "Skipped.", failed: "Not skipped" },
};

function kitFinish() {
  const section = kitSection("When you're done");
  section.className += " kit-finish";
  const job = kitUi.job;
  const row = kitEl("div", "kit-row");
  if (!job) return section;
  for (const [status, words] of Object.entries(KIT_DONE)) {
    if (!STATES.includes(status)) continue;
    const already = job.status_canonical === status;
    const b = kitEl("button", "", already ? words.done : words.label);
    b.type = "button";
    b.disabled = already;
    b.addEventListener("click", () => finishKit(job, status));
    row.appendChild(b);
  }
  if (kitUi.undo && KIT_DONE[job.status_canonical]) {
    const undo = kitEl("button", "", "↶ Undo");
    undo.type = "button";
    undo.addEventListener("click", () => finishKit(job, kitUi.undo));
    row.appendChild(undo);
  }
  section.appendChild(row);
  return section;
}

async function finishKit(job, status) {
  const before = job.status_canonical;
  const words = KIT_DONE[status] || { said: `Put back to ${status}.`, failed: "Not put back" };
  if (!(await changeStatus(job, status))) {
    // changeStatus said why at the top of the page; the kit, where this was
    // pressed and where its success is said, says that nothing happened.
    if (kitUi.job === job) {
      showKitMessage(`${words.failed} — nothing was saved. The message at the top of `
                     + "the page says why.", "error");
    }
    return;
  }
  if (job === selectedJob) els.reportStatus.value = status;
  if (kitUi.job !== job || !kitUi.state) return;
  // From Applied to Skip and back: Undo still means what it was before either.
  if (!KIT_DONE[status]) kitUi.undo = null;
  else if (!KIT_DONE[before]) kitUi.undo = before;
  renderKit(kitUi.state);
  showKitMessage(pending > 0
    ? `${words.said} Press ⇧ Push at the top of the page to send it to your cloud tracker.`
    : words.said, "ok");
}

// The button opens the kit, and closes it again — but a panel showing no kit
// (a refusal's sentence, "…open the kit again") is opened afresh, so the click
// that sentence asks for does what it says.
function toggleKit() {
  if (!selectedJob) return;
  if (!kitUi.panel.hidden && kitUi.state) {
    resetKit();
    return;
  }
  openKit(selectedJob);
}

kitUi.progress.hidden = true;
kitUi.msg.hidden = true;
kitUi.btn.addEventListener("click", toggleKit);

// ── Interview prep ───────────────────────────────────────────────────────────
// One role's interview notes, written on the server from its evaluation, the
// person's profile and anything they know about the interview, with their AI
// key and no web research (POST /api/skills/start; pipeline/app/skills.py says
// what code writes around the AI's text). Watched through /api/tasks/{id}, and
// read back from GET /api/skills/prep/{num}, whose `building` names a prep still
// being written, so a reloaded page finds it again. The button sits outside
// #skill-actions, beside the kit's, since a hosted board's owner prepares too;
// the launchpad's own "Interview prep" is a CLI agent's, with web research.
// It shares the kit's helpers above: elements set as text (kitEl), the row's
// identity, kitFetch and kitRefusal, the task watch and its progress, and the
// refusal that follows the row. The prep itself goes into the report area as
// the server's inert HTML (data.render_markdown_html, as a report's), which is
// the one thing here set through innerHTML; everything else is text.

const prepUi = {
  btn: document.getElementById("prep-btn"),
  bar: document.getElementById("prep-bar"),
  panel: document.getElementById("prep-panel"),
  notes: document.getElementById("prep-notes"),
  hint: document.getElementById("prep-hint"),
  start: document.getElementById("prep-start"),
  cancel: document.getElementById("prep-cancel"),
  progress: document.getElementById("prep-progress"),
  msg: document.getElementById("prep-msg"),
  job: null,        // the row the bar and the panel are for
  state: null,      // the prep as the server last described it
  view: 0,          // bumped when the pane moves on, so an older view's work stops
  watching: null,   // the prep this view is watching
  starting: false,  // a request to start one is out
  showing: false,   // the report area shows the prep rather than the report
  capSaid: false,   // the form says the notes reached their limit
  unplaced: false,  // the server can't place this row, and nothing moved (loadPrep)
};
// One AI call, which the server keeps retrying for up to LLM_JOB_BUDGET (ten
// minutes) plus the call in flight (LLM_TIMEOUT); the watch runs longer (a
// test holds it to those numbers).
const PREP_WATCH_MS = 15 * 60 * 1000;
const PREP_AGAIN_CONFIRM = "Prepare again? This replaces the interview prep you have for this role, and uses your AI key.";
const PREP_OTHER_CONFIRM = "Prepare for this role? The interview prep saved under this title was written for another opening with the same title; this replaces it, and uses your AI key.";
const PREP_HINT = "Written from this role's evaluation and your profile, with your AI key, in a minute or two. Nothing is looked up on the web: the notes end with searches to do yourself. Your notes go to your AI provider with the request, so leave out meeting links, passcodes and phone numbers.";
// Said under Prepare again: the notes a prep was written from are not kept
// (an invite's names and details stay off this server's disk), so the box
// opens empty, and a new prep without them would lose what they told it.
const PREP_NOTES_NOT_KEPT = "Your notes aren't kept with a prep — paste them again to use them in the new one.";
// What the page knows of a prep the server didn't write is only that: an
// agent's, with web research, or one the person edited the banner out of.
const PREP_NOT_OURS = "This role's interview prep wasn't written here (an agent may have written it, with web research), so it isn't replaced here.";
const PREP_NOT_OURS_HOSTED = "This role's interview prep wasn't written on this board, so it isn't replaced. Ask whoever runs this server.";
// Said when the server refuses the row while the reloaded board has it where it
// was, as it was (loadPrep): nothing changed under the tab, so the server's
// "the board changed" would not be true, and asking again gets the same answer.
const PREP_UNPLACED = "The board can't tell which role this is from its company and title, so its interview prep can't be read or prepared here.";

// Interview prep's readiness as the server reports it (features.interview_prep), or null.
function prepFeature() {
  const f = CAPS.features && CAPS.features.interview_prep;
  return f && typeof f === "object" ? f : null;
}

// A server whose features name no interview prep has no prep routes (a page
// reloaded after ⬆ Update, before the restart), so the button goes; one that
// sent no features at all keeps it, and its refusal says why. The button
// stays enabled whatever the server can do: a prep already written is still
// read, and the form says why a new one can't be.
function applyPrepFeature() {
  prepUi.btn.hidden = Boolean(CAPS.features && typeof CAPS.features === "object" && !prepFeature());
}

// Whether this page reads interview prep at all: not where the server says
// the person can't prepare (a viewer's; its reads are refused them too).
function prepOffered() {
  return !prepUi.btn.hidden && !prepUi.btn.classList.contains(MODE_OFF);
}

// The prep's routes, by the row's number and its identity as the board shows
// it, as a status write sends them: a number alone may be another row's now.
function prepUrl(job, tail) {
  return `/api/skills/prep/${encodeURIComponent(String(job.num))}${tail || ""}`
    + `?${new URLSearchParams(rowIdentity(job))}`;
}

function showPrepMessage(text, kind) {
  prepUi.msg.textContent = text || "";
  prepUi.msg.className = "kit-msg" + (kind ? " " + kind : "");
  prepUi.msg.hidden = !text;
}

// Put the bar and the panel away and forget the view: a watch still running for
// it stops at its next tick, while the prep itself goes on and is found again
// through `building` the next time the role is opened.
function resetPrep() {
  prepUi.view += 1;
  prepUi.job = null;
  prepUi.state = null;
  prepUi.watching = null;
  prepUi.starting = false;
  prepUi.showing = false;
  prepUi.bar.hidden = true;
  prepUi.bar.textContent = "";
  prepUi.panel.hidden = true;
  prepUi.notes.value = "";
  prepUi.capSaid = false;
  prepUi.unplaced = false;
  showTaskProgress(prepUi.progress, null);
  showPrepMessage("", "");
}

// Read this row's prep when its report opens: the bar if there is one, and a
// prep still being written is watched. A refusal leaves the bar away, and a
// click on the button reads it again and says why (togglePrep).
async function loadPrepFor(job) {
  if (!prepOffered()) return;
  prepUi.job = job;
  await loadPrep(job, prepUi.view);
}

// GET /api/skills/prep/{num}: the prep as it stands, put in the bar and the
// form. Every read comes here, so a board changed under the tab (409) is
// followed one way whoever asked: reloaded, the row found again by what it is
// (followRefusal, which closes the pane when it is gone), and read once more.
// A refusal of a row the reload shows unmoved is not a board that changed: the
// server can't place that row, and the form says so (`unplaced`), with nothing
// read again until the pane moves on. Any other refusal is said in the form
// when it is open. Returns the prep, or null.
async function loadPrep(job, view) {
  if (prepUi.unplaced) return null;
  for (let follow = true; ; follow = false) {
    let resp;
    let body;
    try {
      resp = await kitFetch(prepUrl(job));
      body = (await resp.json().catch(() => null)) || {};
    } catch (e) {
      if (view === prepUi.view && !prepUi.panel.hidden) showPrepMessage(String(e.message || e), "error");
      return null;
    }
    if (view !== prepUi.view) return null;
    if (resp.ok) {
      prepUi.state = body;
      renderPrepBar();
      renderPrepForm();
      if (body.building && body.building !== prepUi.watching) watchPrep(job, body.building, view);
      return body;
    }
    if (resp.status === 409 && follow) {
      const asked = `${job.num}\n${JSON.stringify(rowIdentity(job))}`;
      let found = null;
      await followRefusal(resp, body, { current: () => view === prepUi.view,
                                        adopt: (row) => { found = row; }, say: () => {} });
      if (!found || view !== prepUi.view) return null;
      prepUi.job = job = found;
      if (`${found.num}\n${JSON.stringify(rowIdentity(found))}` === asked) {
        // The reloaded board has the row at its number, as it was: nothing
        // moved, and the server still can't place the row by what it is (a
        // company and title that both read as empty to the board's identity
        // key, data.row_locator). Reading again would reload the board again
        // and say it changed; the bar stays away and the form says what is.
        prepUi.unplaced = true;
        showPrepMessage("", "");
        renderPrepForm();
        return null;
      }
      continue;
    }
    if (!prepUi.panel.hidden) showPrepMessage(kitRefusal(resp, body), "error");
    return null;
  }
}

// "🎤 Interview prep · prepared 2026-12-09 · View · ⬇ Download", and a line
// when it was made from another evaluation than the role's current one: an
// earlier one of this role's, or another opening's with the same title, whose
// prep shares this one's file.
function renderPrepBar() {
  const bar = prepUi.bar;
  const s = prepUi.state;
  bar.textContent = "";
  bar.hidden = !(s && s.exists);
  if (bar.hidden) return;
  const line = kitEl("div", "kit-row");
  line.appendChild(kitEl("strong", "", "🎤 Interview prep"));
  line.appendChild(kitEl("span", "hint", s.ours
    ? `prepared ${s.prepared_at}`
    : `not written here · ${s.prepared_at}`));
  const view = kitEl("button", "", prepUi.showing ? "← Back to the evaluation" : "View");
  view.type = "button";
  view.disabled = !prepUi.showing && !s.html;
  view.addEventListener("click", () => (prepUi.showing ? showEvaluation() : showPrep()));
  line.appendChild(view);
  const file = kitEl("a", "kit-download", "⬇ Download");
  file.href = prepUrl(prepUi.job, "/file");
  file.setAttribute("download", "");
  line.appendChild(file);
  bar.appendChild(line);
  if (s.other_opening) {
    bar.appendChild(kitEl("p", "hint",
      `Written for another opening with the same title (evaluation #${s.from_report}); this `
      + `role's is #${s.current_report}. Preparing here replaces it.`));
  } else if (s.stale) {
    bar.appendChild(kitEl("p", "hint", Number(s.from_report) < Number(s.current_report)
      ? `Made from an earlier evaluation of this role (#${s.from_report}); it has been `
        + `evaluated again since (#${s.current_report}). Prepare again to use the new one.`
      : `Made from evaluation #${s.from_report}, not this role's current one `
        + `(#${s.current_report}). Prepare again to write it from that one.`));
  }
}

// The prep in the report area, as the server rendered it (inert, as a report
// is), and the bar's View becomes the way back.
function showPrep() {
  if (!prepUi.state || !prepUi.state.html) return;
  reportBodyShown += 1;
  els.reportBody.innerHTML = prepUi.state.html;
  linksOpenAside(els.reportBody);
  prepUi.showing = true;
  renderPrepBar();
}

function showEvaluation() {
  prepUi.showing = false;
  renderPrepBar();
  if (selectedJob) showReportBody(selectedJob);
}

// The panel's Prepare as the prep stands and the server's readiness: Prepare
// again over this role's (with a confirm), Prepare over another opening's
// (with one too), none over a prep the server didn't write, and none while the
// server says it can't — the reason said instead, with ⚙ Setup's link when the
// person can close it there.
function renderPrepForm() {
  const f = prepFeature();
  const s = prepUi.state || {};
  const busy = Boolean(prepUi.starting || prepUi.watching);
  const unplaced = Boolean(prepUi.unplaced);
  const notOurs = Boolean(s.exists && !s.ours);
  const blocked = Boolean(f && f.available === false);
  const again = Boolean(s.exists && s.ours && !s.other_opening);
  prepUi.start.textContent = again ? "↻ Prepare again" : "Prepare";
  prepUi.start.disabled = busy || unplaced || notOurs || blocked;
  prepUi.notes.disabled = busy;
  prepUi.hint.textContent = unplaced ? PREP_UNPLACED
    : notOurs ? (hostedMode() ? PREP_NOT_OURS_HOSTED : PREP_NOT_OURS)
    : blocked ? (f.message || "") : again ? `${PREP_HINT} ${PREP_NOTES_NOT_KEPT}` : PREP_HINT;
  const said = unplaced || (blocked && !notOurs);
  prepUi.hint.className = said ? "hint kit-blocked" : "hint";
  if (!unplaced && blocked && !notOurs && setupCanFix(f)) prepUi.hint.appendChild(kitSetupLink());
}

// A paste longer than the box takes is cut by the browser without a word (the
// box's maxlength is the server's limit), so the form says so when the notes
// reach it, and stops saying so when they are shorter again.
function notePrepNotesCap() {
  const cap = Number(prepUi.notes.maxLength) || 0;
  const full = cap > 0 && prepUi.notes.value.length >= cap;
  if (full) {
    showPrepMessage(`Your notes reached the ${cap.toLocaleString("en-US")}-character limit, so `
      + "anything past it was left out — keep the part about who you're meeting and the format.",
                    "warn");
  } else if (prepUi.capSaid) {
    showPrepMessage("", "");
  }
  prepUi.capSaid = full;
}

// The button opens the form and puts it away again; a prep being written goes
// on either way, its progress in the form. Opening reads the prep again when
// the read as the role opened came to nothing, so the form says why there is
// no bar (a row the server can't place is not read again: the form already
// says that), and asks the server's readiness again: a key saved in ⚙ Setup
// since the page loaded is the usual reason it changed.
async function togglePrep() {
  if (!selectedJob) return;
  if (!prepUi.panel.hidden) {
    prepUi.panel.hidden = true;
    return;
  }
  const view = prepUi.view;
  prepUi.job = prepUi.job || selectedJob;
  prepUi.panel.hidden = false;
  if (!prepUi.watching) showPrepMessage("", "");
  renderPrepForm();
  if (!prepUi.state && !prepUi.watching) await loadPrep(prepUi.job, view);
  if (view === prepUi.view && await askFeatures()) renderPrepForm();
}

// Ask the server to write this role's prep, then watch it. A request for a
// role already being prepared (a second tab) is answered with that prep's id,
// so it is watched rather than started twice.
async function startPrep() {
  const job = prepUi.job || selectedJob;
  const view = prepUi.view;
  if (!job || prepUi.starting || prepUi.watching || prepUi.unplaced) return;
  const again = Boolean(prepUi.state && prepUi.state.exists && prepUi.state.ours);
  if (again && !confirm(prepUi.state.other_opening ? PREP_OTHER_CONFIRM : PREP_AGAIN_CONFIRM)) return;
  prepUi.starting = true;
  renderPrepForm();
  showPrepMessage("Starting…", "");
  let resp;
  let body;
  try {
    resp = await kitFetch("/api/skills/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ skill: "interview-prep", num: String(job.num), ...rowIdentity(job),
                             notes: prepUi.notes.value, force: again }),
    });
    body = (await resp.json().catch(() => null)) || {};
  } catch (e) {
    if (view !== prepUi.view) return;
    prepUi.starting = false;
    renderPrepForm();
    showPrepMessage(String(e.message || e), "error");
    return;
  }
  if (view !== prepUi.view) return;
  prepUi.starting = false;
  if (!resp.ok || !body.task_id) {
    renderPrepForm();
    await followRefusal(resp, body, { current: () => view === prepUi.view,
                                      adopt: (row) => { prepUi.job = row; },
                                      say: showPrepMessage });
    // A 409 may mean another tab prepared it, or is preparing it now: read
    // the prep again, so the form and the bar say what is there.
    if (resp.status === 409 && view === prepUi.view && prepUi.job) await loadPrep(prepUi.job, view);
    return;
  }
  showPrepMessage("", "");
  watchPrep(job, body.task_id, view);
}

// Watch one prep (watchTask) in the panel until it is written — then it is
// read again and shown — fails, or can't be followed. Lost track of (the
// server restarted), it is read again too: the prep may have been saved first.
function watchPrep(job, taskId, view) {
  prepUi.watching = taskId;
  prepUi.panel.hidden = false;
  renderPrepForm();
  const took = (t) => `Writing for ${t} — interview prep usually takes a minute or two.`;
  showTaskProgress(prepUi.progress, { steps: [], elapsed: 0 }, took);
  // What ends the watch is said in the form, opened again if it was put away.
  const stop = (text, kind) => {
    prepUi.watching = null;
    showTaskProgress(prepUi.progress, null);
    renderPrepForm();
    showPrepMessage(text, kind);
    if (text) prepUi.panel.hidden = false;
  };
  const keeps = `${SIGNED_OUT} Your interview prep keeps being written, and will be here when you open this role again.`;
  watchTask(taskId, {
    watchMs: PREP_WATCH_MS,
    current: () => view === prepUi.view,
    progress: (task) => showTaskProgress(prepUi.progress, task, took),
    done: async () => {
      stop("", "");
      const state = await loadPrep(job, view);
      if (!state || typeof state !== "object" || view !== prepUi.view) return;
      if (state.exists) {
        // Written: the notes it was written from go with it, so Prepare again
        // opens on an empty box, as its hint (PREP_NOTES_NOT_KEPT) says.
        prepUi.notes.value = "";
        prepUi.capSaid = false;
        prepUi.panel.hidden = true;
        showPrep();
        return;
      }
      showPrepMessage("The interview prep was written, but it can't be read back — reload the page.", "warn");
    },
    failed: async (error) => stop(error || "The interview prep couldn't be written.", "error"),
    stop: async (text, kind, why) => {
      stop(text, kind);
      if (why === "lostTrack") await loadPrep(job, view);
    },
    said: {
      signedOut: keeps,
      unreachable: hostedMode() ? keeps
        : "Lost contact with the server — check that it's still running, then reload the page.",
      lostTrack: "Lost track of the interview prep — the server may have restarted. If it was "
        + "saved first, it is shown above; if not, prepare it again.",
      deadline: "The interview prep is taking far longer than it should, so the page stopped "
        + "watching it. Open this role again in a few minutes to see whether it was saved.",
    },
  });
}

prepUi.progress.hidden = true;
prepUi.msg.hidden = true;
prepUi.btn.addEventListener("click", togglePrep);
prepUi.start.addEventListener("click", startPrep);
prepUi.notes.addEventListener("input", notePrepNotesCap);
prepUi.cancel.addEventListener("click", () => { prepUi.panel.hidden = true; });

// Boot: populate capabilities + the board, check for a template update and
// read the local search config. Those two wait for capabilities: a hosted
// board hides ⬆ Update and the run-local panel by design, and answered first,
// the check would show the button until they landed, and the read is refused.
const capsLoaded = loadCaps();
Promise.all([loadJobs(), capsLoaded]).then(openLinkedApplication);
capsLoaded.finally(checkTemplateUpdate);
capsLoaded.finally(loadLocalSearchIfShown);
setInterval(rereadSends, 10 * 1000);
document.addEventListener("visibilitychange", rereadSends);     // back from their email, say

// ── Add Job modal ────────────────────────────────────────────────────────────

const addJobModal  = document.getElementById("add-job-modal");
const addJobForm   = document.getElementById("add-job-form");
const addJobStatus = document.getElementById("add-job-status");
const addJobSubmit = document.getElementById("add-job-submit");
const addJobJd     = document.getElementById("add-job-jd");
const addJobJdNote = document.getElementById("add-job-jd-note");
const addJobJdMark = document.getElementById("add-job-jd-required");
const addJobJdLabel = document.getElementById("add-job-jd-label");
const evalStatus   = document.getElementById("eval-status");
// The optional wording is index.html's; read once so a paste-only open can be undone.
const ADD_JOB_JD_OPTIONAL = addJobJdNote.textContent;
const ADD_JOB_JD_PASTE_ONLY = "(this server can't open links, so paste the description here)";
// What the page says when a request never reached the board. Behind the
// sign-in proxy an expired session is sent to sign in: a redirect the fetch
// follows (the response is `redirected`) or one it cannot (it throws). The
// Setup wizard says the same words (tests/test_app_static_mode.py holds the
// two equal).
const SIGNED_OUT = "You may have been signed out — reload this page.";
// A request fetch itself threw on (a TypeError): it never reached the board.
// Behind the sign-in proxy that is most often an expired session, whose
// redirect to GitHub a fetch cannot follow, and the browser's own words
// ("Failed to fetch") say nothing to the person there.
const UNREACHABLE = "Couldn't reach the board — check your connection, or reload the page to sign in again, then try again.";

// What a button's failed request is said as: UNREACHABLE on a hosted board
// when it never got there (fetch threw a TypeError), and on this machine
// `unreached` when the caller has words for that; else the error's own text —
// the board's sentence for an answer it gave, which the page threw on.
function requestFailedText(e, unreached) {
  if (e instanceof TypeError) {
    if (hostedMode()) return UNREACHABLE;
    if (unreached) return unreached;
  }
  return String((e && e.message) || e);
}

// Add-Job's readiness as the server reports it (features.add_job), or null from
// a server too old to report it, which answers a submit with its own sentence.
function addJobFeature() {
  const f = CAPS.features && CAPS.features.add_job;
  return f && typeof f === "object" ? f : null;
}

// Whether ⚙ Setup can close a gap — a feature's first blocker (its `who`), or
// one gap from its `missing`: not when it is the server's own (who: "admin"),
// and not where the page hides Setup, since a link to a wizard that cannot
// save there is a dead end for someone who cannot fix the server either. On a
// hosted board the person's own profile and AI key are theirs (who: "you"),
// and the owner's page shows Setup, so those gaps get the link.
function setupCanFix(gap) {
  if (gap && gap.who === "admin") return false;
  const link = document.getElementById("setup-link");
  return !(link && link.classList.contains(MODE_OFF));
}

// The gap a refusal names: the route answers a readiness refusal with that
// gap's own sentence (features), so it is found by it. Null for any other
// refusal, or a server whose `missing` carries bare codes.
function refusedGap(feature, detail) {
  const missing = feature && Array.isArray(feature.missing) ? feature.missing : [];
  return missing.find((g) => g && typeof g === "object" && g.message === detail) || null;
}

function appendSetupLink() {
  const link = document.createElement("a");
  link.href = "/onboard";
  link.textContent = " → ⚙ Setup";
  link.style.marginLeft = "6px";
  addJobStatus.appendChild(link);
}

// Whether Evaluate is disabled by the server's readiness (rather than by a
// submit in flight), so a gap that closes while the form is open re-enables it.
let addJobBlocked = false;

// Applied on every open, and again whenever a fresh answer lands
// (refreshAddJobFeature), so it is idempotent in both directions.
// A feature the server cannot run keeps its toolbar button and explains itself
// here, with Evaluate disabled: a disabled button gives a person no reason.
// The description box shows only for a server that declares `features`, which
// is the server that reads `jd_text`: an older one drops the key unread and
// evaluates whatever the link gives, so offering the box there would invite a
// paste nothing uses.
function applyAddJobFeature() {
  const f = addJobFeature();
  addJobJdLabel.hidden = !f;
  addJobJd.hidden = !f;
  const pasteOnly = Boolean(f && f.paste_only);
  addJobJd.required = pasteOnly;
  addJobJdMark.hidden = !pasteOnly;
  addJobJdNote.textContent = pasteOnly ? ADD_JOB_JD_PASTE_ONLY : ADD_JOB_JD_OPTIONAL;
  if (!f || f.available !== false) {
    if (addJobBlocked) {
      addJobBlocked = false;
      addJobStatus.hidden = true;
      addJobStatus.className = "add-job-status";
      addJobSubmit.disabled = false;
    }
    return;
  }
  addJobBlocked = true;
  addJobSubmit.disabled = true;
  const canFix = setupCanFix(f);
  setAddJobStatus(f.message || (canFix
    ? "Evaluating a job isn't set up yet — finish Setup first."
    : "Evaluating a job isn't set up on this server yet. Ask whoever runs this server."), "warn");
  if (canFix) appendSetupLink();
}

// Readiness is the server's answer now, not at page load: a key saved through
// ⚙ Setup in this tab (then Back, which restores this page from the cache) or
// added by whoever runs a hosted board while the page sat open must not leave
// Evaluate — or the apply kit — disabled until a reload nobody is told to do.
// Only `features` is taken — the rest of CAPS drives controls these do not own
// — and a failed ask (false) keeps the answer already shown.
async function askFeatures() {
  try {
    const resp = await fetch("/api/capabilities");
    if (!resp.ok) return false;
    const fresh = await resp.json();
    if (!fresh || !fresh.features || typeof fresh.features !== "object") return false;
    CAPS.features = fresh.features;
    return true;
  } catch { return false; }
}

async function refreshAddJobFeature() {
  if (!(await askFeatures())) return;
  if (!addJobModal.hidden) applyAddJobFeature();
}

function openAddJobModal() {
  addJobForm.reset();
  addJobStatus.hidden = true;
  addJobStatus.className = "add-job-status";
  addJobSubmit.disabled = false;
  addJobBlocked = false;
  applyAddJobFeature();
  addJobModal.hidden = false;
  document.getElementById("add-job-url").focus();
  refreshAddJobFeature();
}

window.addEventListener("pageshow", (e) => {
  if (e.persisted && !addJobModal.hidden) refreshAddJobFeature();
  if (e.persisted && kitBlocked(kitFeature())) refreshKitFeature();
});

function closeAddJobModal() {
  addJobModal.hidden = true;
}

function setAddJobStatus(text, kind) {
  addJobStatus.textContent = text;
  addJobStatus.className = "add-job-status" + (kind ? " " + kind : "");
  addJobStatus.hidden = false;
}

function showEvalStatus(text, kind) {
  evalStatus.className = "eval-status" + (kind ? " " + kind : "");
  evalStatus.innerHTML = "";
  if (kind === "pending") {
    const dot = document.createElement("span");
    dot.className = "eval-status-dot";
    evalStatus.appendChild(dot);
  }
  const span = document.createElement("span");
  span.textContent = text;
  evalStatus.appendChild(span);
  evalStatus.hidden = false;
}

// How long the page watches one evaluation. Ten minutes would be the server's
// own per-job LLM budget alone (LLM_JOB_BUDGET, 600 s by default), before the
// page fetch and a merge that may wait 150 s for another merge's lock, so the
// watch runs past all three: an evaluation that will finish is not abandoned,
// and one that never will ends in a sentence rather than a dot pulsing forever.
const ADD_JOB_POLL_MS = 3000;
const ADD_JOB_WATCH_MS = 15 * 60 * 1000;
// Polls in a row that got no answer at all before the page stops and says why,
// rather than watching to its deadline: past a blip (12 s), it is a server that
// stopped or, behind the sign-in proxy, a session that expired, whose redirect
// to sign in a fetch cannot follow. A gateway's 502 while the board restarts is
// an answer, and keeps the watch going.
const ADD_JOB_POLL_MISSES = 4;

// A chain of timeouts rather than an interval, so a slow answer cannot overlap
// the next request and a terminal answer is acted on exactly once.
function pollAddJobStatus(jobId) {
  const deadline = Date.now() + ADD_JOB_WATCH_MS;
  let misses = 0;
  const tick = async () => {
    let resp = null;
    let body = {};
    try {
      resp = await fetch(`/api/jobs/add-status/${encodeURIComponent(jobId)}`);
      body = await resp.json().catch(() => ({}));
    } catch (_) { /* no answer — counted below */ }
    // A redirect is the sign-in proxy's, whose page is no answer about the job.
    if (resp && resp.redirected) {
      showEvalStatus(`${SIGNED_OUT} If the job was added, it will be on the board.`, "warn");
      return;
    }
    misses = resp ? 0 : misses + 1;
    if (misses >= ADD_JOB_POLL_MISSES) {
      showEvalStatus(hostedMode()
        ? `${SIGNED_OUT} If the job was added, it will be on the board.`
        : "Lost contact with the server — check that it's still running, then reload the page "
          + "to see whether the job was added.", "warn");
      return;
    }
    // An unknown id stays unknown (the server restarted, or forgot the task),
    // so retrying it would show "evaluating" for good.
    if (resp && resp.status === 404) {
      showEvalStatus("Lost track of this evaluation — the server may have restarted. "
        + "Reload the page to see whether it was added.", "warn");
      return;
    }
    if (resp && resp.ok && body.status === "done") {
      await finishAddJob(body.result || {});
      return;
    }
    if (resp && resp.ok && body.status === "error") {
      showEvalStatus(body.error || "Evaluation failed", "error");
      return;
    }
    if (Date.now() >= deadline) {
      showEvalStatus("This evaluation is taking far longer than it should, so the page stopped "
        + "watching it. Reload the page in a few minutes to see whether it was added.", "warn");
      return;
    }
    setTimeout(tick, ADD_JOB_POLL_MS);
  };
  setTimeout(tick, ADD_JOB_POLL_MS);
}

// `merged === false` is a report written whose row did not reach the tracker
// cleanly, so it is not shown as a success. An older server sends no `merged`
// and keeps the success line it always had; `jd_note` says what the evaluation
// read when it was not the posting itself.
async function finishAddJob(r) {
  const score = Number(r.score);
  const scoreText = r.score != null && Number.isFinite(score) ? ` · score ${score.toFixed(1)}/5` : "";
  const coRole = [r.company, r.role].filter(Boolean).join(" — ");
  const what = `${r.report_num ? "#" + r.report_num : "the job"}${coRole ? " — " + coRole : ""}${scoreText}`;
  const jdNote = r.jd_note ? ` ${r.jd_note}` : "";
  if (r.merged === false) {
    const why = r.merge_note || ("The report was written, but adding the role to the board "
      + "didn't finish." + (hostedMode() ? " Ask whoever runs this server."
                                         : " The terminal running the UI says why."));
    showEvalStatus(`Evaluated ${what}. ${why}${jdNote}`, "warn");
  } else {
    showEvalStatus(`Added ${what}${jdNote ? "." + jdNote : ""}`, "ok");
  }
  // Whatever did merge is on disk either way; a failed reload keeps the line above.
  await loadJobs().catch(() => {});
}

document.getElementById("add-job-btn").addEventListener("click", openAddJobModal);
document.getElementById("add-job-close").addEventListener("click", closeAddJobModal);
document.getElementById("add-job-cancel").addEventListener("click", closeAddJobModal);
addJobModal.addEventListener("click", (e) => { if (e.target === addJobModal) closeAddJobModal(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !addJobModal.hidden) closeAddJobModal(); });

// The server's own sentence when it sent one. A proxy's refusal is HTML, and
// the one a pasted description invites is 413, so that one is said plainly.
// Hosted, the reader has no terminal to look in, so a status code alone would
// leave them nothing to do; the local wording is the one it always was.
function addJobRefusal(resp, body) {
  if (typeof body.detail === "string" && body.detail) return body.detail;
  if (resp.status === 413) return "That description is too long to send — paste just the job's own text.";
  if (hostedMode()) {
    return `The board couldn't take this just now (error ${resp.status}) — try again in a minute, `
      + "and if it keeps happening, ask whoever runs this server.";
  }
  return `Request failed (${resp.status})`;
}

addJobForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const feature = addJobFeature();
  // Evaluate is disabled while the server says this can't run; Enter in a
  // field must not get round it.
  if (feature && feature.available === false) return;
  const url     = document.getElementById("add-job-url").value.trim();
  const company = document.getElementById("add-job-company").value.trim();
  const role    = document.getElementById("add-job-role").value.trim();
  const jd_text = addJobJd.value.trim();
  const pasteOnly = addJobJd.required;
  if (!url) return;
  // The browser enforces `required` too, but not on whitespace alone.
  if (pasteOnly && !jd_text) {
    setAddJobStatus("Paste the job description first — this server can't open links.", "error");
    addJobJd.focus();
    return;
  }

  addJobSubmit.disabled = true;

  let resp;
  try {
    resp = await fetch("/api/jobs/add-async", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, company, role, jd_text }),
    });
    // The sign-in proxy sent an expired session to sign in, and the page it
    // answered with is no answer from the board: nothing was started.
    if (resp.redirected) {
      setAddJobStatus(SIGNED_OUT, "error");
      addJobSubmit.disabled = false;
      return;
    }
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      setAddJobStatus(addJobRefusal(resp, body), "error");
      // Setup's link when the gap refused is one it closes (the profile's 409
      // as well as a key's 503); else, as before, a readiness 503 the
      // feature's own `who` says Setup can fix.
      const gap = refusedGap(feature, body.detail);
      if (gap ? setupCanFix(gap) : resp.status === 503 && setupCanFix(feature)) appendSetupLink();
      addJobSubmit.disabled = false;
      return;
    }
    closeAddJobModal();
    // On what was sent, not on whether the server can open links: a server
    // given a description evaluates it and fetches nothing, whichever it is.
    showEvalStatus(jd_text
      ? "Evaluating job from the description you pasted… (20–60 s)"
      : "Evaluating job — fetching description and running LLM… (20–60 s)", "pending");
    pollAddJobStatus(body.job_id);
  } catch (err) {
    // fetch itself failed, said as every other button says it.
    setAddJobStatus(requestFailedText(err), "error");
    addJobSubmit.disabled = false;
  }
});

// Capabilities can land after a quick first open; an open modal catches up.
capsLoaded.then(() => { if (!addJobModal.hidden) applyAddJobFeature(); }, () => {});
