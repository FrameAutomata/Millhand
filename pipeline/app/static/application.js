// ── One application ──────────────────────────────────────────────────────────
// The employer's form for one role, filled in on the server, looked over here and
// sent when the person approves it, or by itself where they switched Auto on (auto.js).
// (/api/application/…; pipeline/application_card.py says what the card holds.) Loaded
// before app.js, whose helpers (kitEl, kitFetch, watchTask, …) it uses only once
// something is pressed.
//
// The person decides from what is on this card, so: a value is shown as the server
// says it is sent; Approve is off while a change is still unsaved on the screen; a
// line that has them agree to something is shown whole, stays where it is once
// agreed to, and has a button of its own; and everything from the form, a posting
// or the record is set as text, never as markup.

const appUi = {
  btn: document.getElementById("application-btn"),
  panel: document.getElementById("application-panel"),
  stop: document.getElementById("stop-btn"),
  codeWanted: document.getElementById("code-wanted"),
  codeInAnswers: document.getElementById("answers-code"),        // My answers and Auto lie over the board and the card
  codeInAuto: document.getElementById("auto-code"),
  job: null,        // the row the card is about
  card: null,       // the card as the server last described it
  view: 0,          // bumped when the card is put away, so an older view's watch stops
  watching: null,   // {id, doing}: what this view is watching
  sending: false,   // a request is out
  editing: 0,       // answers being changed and not saved
  old: false,       // something else changed while an answer was, so the card is to be read again
  settling: 0,      // how many saves redrew the card a moment ago
  rereading: false, // the list is being read again for one that is being sent
  reread: 0,        // when that was last done
  mine: new Set(),  // the questions that needed the person, which stay in place once answered
  msg: null,
  progress: null,
  buttons: [],      // what is off while something runs or a change is unsaved
};
// A send waits for the ones ahead of it (server._APPLICATION_TURN), then runs.
const APPLICATION_WATCH_MS = 90 * 60 * 1000;
const APPLICATION_SETTLE_MS = 600;
const AUTO_REREAD_MS = 60 * 1000;
const APPLICATION_TAGS = {
  "ready": "Waiting for your OK", "not sent": "Not sent", "open": "Not finished",
  "approved": "Being sent", "sending": "Being sent", "code": "Needs the code from your email", "unconfirmed": "May have been sent",
  "by hand": "Yours to do by hand",
};
const GOES = "Goes by itself";
const APPLICATION_RUNS = {
  start: (t) => `Getting it ready for ${t}. This can take a few minutes, and nothing is sent.`,
  fill: (t) => `Filling in the form for ${t}. Nothing is sent.`,
  send: (t, coded) => coded ? `On its way for ${t}. Keep this page open: it asks again if the code isn't taken.`
    : `On its way for ${t}. It waits its turn if others are ahead of it. ${appUi.card.check
      ? "Keep this page open: the employer's site may email you a code to enter here." : "You can close this page."}`,
};
const APPLICATION_WAITS = () => "Nothing more is sent until you enter it.";

// Whether this role has an application waiting for something, and what the list says
// of it. Nobody else is shown one: a viewer's card would only answer 403.
function applicationOf(j) {
  if (j.status_canonical !== "Evaluated" || appUi.btn.classList.contains(MODE_OFF)) return "";
  return APPLICATION_TAGS[j.application] ? j.application : "";
}

function applicationTag(j) {
  const state = applicationOf(j);
  if (!state && j.sent_already && j.status_canonical === "Evaluated") {
    return ` <span class="skip-tag application-tag" title="${escapeAttr(
      "An application for this job was sent from another row, or for a job with the same title at the same employer. Check that before you apply.")}">Sent already?</span>`;
  }
  if (!state) return "";
  const good = state === "ready" ? " application-ready" : "";
  const says = state === "ready" && j.application_goes ? GOES : APPLICATION_TAGS[state];
  return ` <span class="skip-tag application-tag${good}" title="${escapeAttr(
    "This role's application form. Open the role to see it.")}">✍ ${escapeHtml(says)}</span>`;
}

// ── the button and the switch ──

function applicationFeature() {
  const f = CAPS.features && CAPS.features.application;
  return f && typeof f === "object" ? f : null;
}

// Hidden where the board has nowhere to fill in a form (a limit, which nobody using it
// can change) and on a server too old to have the routes. Otherwise it stays, and the
// card says what is missing.
function applyApplicationFeature() {
  const f = applicationFeature();
  const never = !f || (Array.isArray(f.limits) && f.limits.includes("no_forms"));
  appUi.btn.hidden = never;
  appUi.stop.hidden = never;
  showStopSwitch();
}

function showStopSwitch() {
  const stopped = Boolean(CAPS.applications_stopped);
  appUi.stop.textContent = stopped ? "▶ Applications are stopped: switch back on" : "⏸ Stop applications";
  appUi.stop.classList.toggle("stopped", stopped);
}

async function pressStopSwitch() {
  const want = !CAPS.applications_stopped;
  appUi.stop.disabled = true;
  let coded = false;
  try {
    const resp = await kitFetch("/api/application/stop", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ stopped: want }),
    });
    const body = (await resp.json().catch(() => null)) || {};
    if (!resp.ok) throw new Error(kitRefusal(resp, body));
    CAPS.applications_stopped = Boolean(body.stopped);
    if (body.stopped) {              // which takes back every yes that hadn't gone
      const ends = { "approved": "not sent", "code": "by hand" };
      coded = JOBS.some((j) => applicationOf(j) === "code");
      for (const j of JOBS) j.application = ends[j.application] || j.application;
      render();
    }
    showAction(body.stopped
      ? "Applications are stopped. Nothing is filled in or sent, and one that was waiting to be sent needs a new yes."
        + (coded ? " One was waiting for the code from your email, so that one is yours to finish by hand." : "")
        + (body.on_its_way ? " One was already on its way to the employer and can't be called back." : "")
      : "Applications are switched back on." + (CAPS.auto ? " Auto starts afresh: what was ready before waits for your yes." : ""),
    body.stopped ? "warn" : "ok");
  } catch (e) {
    showAction(`${want ? "Not stopped" : "Not switched back on"}. ${e.message || e}`, "error");
  }
  appUi.stop.disabled = false;
  showStopSwitch();
  rereadApplication();
}

// Something outside the card changed: read it again, once nothing on it is half written.
// A run that is being watched reads it when it ends.
async function rereadApplication() {
  if (!appUi.card || appUi.watching || appUi.sending) return;
  appUi.old = appUi.editing > 0;
  if (!appUi.old && await loadApplication(appUi.job, appUi.view)) sayApplication("", "");
}

// The card or the question was put back as it was before an edit.
function editCancelled() {
  applyApplicationButtons();
  if (appUi.old) rereadApplication();
}

// ── opening, reading, changing ──

function resetApplication() {
  appUi.view += 1;
  Object.assign(appUi, { job: null, card: null, watching: null, sending: false, editing: 0, old: false, mine: new Set(), buttons: [],
                         msg: null, progress: null });
  appUi.panel.hidden = true;
  appUi.panel.textContent = "";
  showCodeWanted();
}

async function openApplication(job) {
  resetKit();                       // its "Mark Applied" isn't how this one is sent
  resetApplication();
  const view = appUi.view;
  appUi.job = job;
  appUi.msg = kitEl("p", "kit-msg");
  appUi.progress = kitEl("div", "kit-progress");
  appUi.progress.hidden = true;
  appUi.panel.hidden = false;
  appUi.panel.appendChild(appUi.msg);
  showCodeWanted();
  sayApplication("Opening the application…", "");
  if (await loadApplication(job, view)) sayApplication("", "");
}

function toggleApplication() {
  if (!selectedJob) return;
  if (!appUi.panel.hidden && appUi.card) resetApplication();
  else openApplication(selectedJob);
}

// A message's link, /?application=<ref>, opens that role with its card. It stays in the
// address, so a phone that loads the page again comes back to it.
function openLinkedApplication() {
  const ref = new URLSearchParams(location.search).get("application");
  if (!ref) return;
  if (appUi.btn.classList.contains(MODE_OFF)) {
    showAction("Applications can only be opened on the computer this board runs on. Open the link there.", "warn");
    return;
  }
  const job = JOBS.find((j) => j.application_ref === ref);
  if (!job) {
    showAction("That application isn't on this board. It is on the computer that filled it in, unless its role is gone.", "warn");
    return;
  }
  if (!job.report_num) {
    showAction(`This role has no report, so the board can't open it. In a terminal: python -m pipeline.apply_form ${job.num}`, "warn");
    return;
  }
  openRoleAndCard(job);
}

function openRoleAndCard(job) {
  if (applicationOf(job)) view = "ready";
  openReport(job);
  if (selectedJob === job && appUi.job !== job) openApplication(job);
}

// An employer's site waits a few minutes for a code from their email, and the card that
// asks for it isn't the one that is open.
function showCodeWanted() {
  const job = JOBS.find((j) => applicationOf(j) === "code" && j.report_num && !(appUi.job && appUi.job.num === j.num));
  appUi.codeWanted.hidden = !job;
  appUi.codeWanted.onclick = () => openRoleAndCard(job);
  const open = appUi.card && appUi.card.state === "code";
  for (const [strip, close] of [[appUi.codeInAnswers, () => closeAnswers()], [appUi.codeInAuto, () => closeAuto()]]) {
    strip.hidden = !job && !open;
    strip.onclick = () => { if (close() && !open) openRoleAndCard(job); };
  }
}

// One that is being sent changes without this page: it was loaded again meanwhile, or
// another device or a terminal has it. So the list is read again until that is over, but
// not for the one whose open card is watched, nor under a card that is being dragged. With
// Auto on, one that is ready, or that didn't go, may go at any time, so then it is read once
// a minute. The open card is read again only if its row says something new: that puts off
// its going.
async function rereadSends() {
  const watched = appUi.watching && appUi.job.num;
  const soon = CAPS.auto && Date.now() - appUi.reread >= AUTO_REREAD_MS;
  const read = ["approved", "sending", "code", ...(soon ? ["ready", "not sent"] : [])];
  const going = (j) => read.includes(applicationOf(j)) && j.num !== watched;
  if (document.hidden || appUi.rereading || !JOBS.some(going) || document.querySelector(".dragging")) return;
  const card = appUi.job;
  const said = card && card.application;
  Object.assign(appUi, { rereading: true, reread: Date.now() });
  await reloadRows();
  appUi.rereading = false;
  // The board leaves one alone that was opened in the last ten minutes: say that it still is.
  const open = card && appUi.job && appUi.job.num === card.num;
  if (open && CAPS.auto && appUi.editing) {
    kitFetch(`/api/application/${encodeURIComponent(String(card.num))}?${new URLSearchParams(rowIdentity(card))}`).catch(() => null);
  }
  if (open && appUi.job.application !== said) rereadApplication();
}

function sayApplication(text, kind) {
  if (!appUi.msg) return;
  appUi.msg.textContent = text || "";
  appUi.msg.className = "kit-msg" + (kind ? " " + kind : "");
  appUi.msg.hidden = !text;
  if (kind === "error") appInView(appUi.msg);
}

// What was pressed is often a long way below what then changes. Centred, since the
// report's header stays at the top of the pane.
function appInView(el) {
  if (el) el.scrollIntoView({ block: "center" });
}

async function applicationRefused(resp, body, view) {
  await followRefusal(resp, body, { current: () => view === appUi.view,
                                    adopt: (row) => { appUi.job = row; }, say: sayApplication });
}

// Read the card and draw it, or say why it can't be read. What the server is doing with
// it is watched, which is how a page opened again finds a run.
async function loadApplication(job, view) {
  let resp;
  let body;
  try {
    const query = new URLSearchParams(rowIdentity(job));
    resp = await kitFetch(`/api/application/${encodeURIComponent(String(job.num))}?${query}`);
    body = (await resp.json().catch(() => null)) || {};
  } catch (e) {
    if (view === appUi.view) sayApplication(String(e.message || e), "error");
    return false;
  }
  if (view !== appUi.view) return false;
  if (!resp.ok) {
    await applicationRefused(resp, body, view);
    return false;
  }
  freshApplication(body);
  return true;
}

// A card straight from the server, which alone says how things stand now.
function freshApplication(card) {
  appUi.old = false;
  CAPS.applications_stopped = Boolean(card.stopped);
  showStopSwitch();
  showApplication(card);
  showCodeWanted();
}

// POST one of the card's requests. The answer's body, or null when it was refused, which
// `say(sentence)` is told; without `say` the card says it and is read again.
async function applicationPost(path, extra, say) {
  const { job, view } = appUi;
  appUi.sending = true;
  applyApplicationButtons();
  let resp = null;
  let body = null;
  let failed = "";
  try {
    resp = await kitFetch(`/api/application/${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ num: String(job.num), ...rowIdentity(job), ...extra }),
    });
    body = (await resp.json().catch(() => null)) || {};
  } catch (e) {
    failed = String(e.message || e);
  }
  if (view !== appUi.view) return null;
  appUi.sending = false;
  applyApplicationButtons();
  if (!failed && resp.ok) return body;
  if (say) say(failed || kitRefusal(resp, body));
  else if (failed) sayApplication(failed, "error");
  else {
    await applicationRefused(resp, body, view);
    if (view === appUi.view && appUi.job) await loadApplication(appUi.job, view);
  }
  return null;
}

// start, fill, send: each answers a task, which is watched.
async function runApplication(doing, extra) {
  if (appUi.sending || appUi.watching) return;
  sayApplication("", "");
  const { job, view } = appUi;
  const body = await applicationPost(doing, extra || {});
  if (!body || !body.task_id) return;
  watchApplication(job, { id: body.task_id, doing }, view);
  if (doing === "send") await loadApplication(job, view);     // approved now, and can be taken back
}

async function changeApplication(path, extra, say) {
  const body = await applicationPost(path, extra, say);
  if (!body) return false;
  // Saving one answer moves the next one up, so every button is off for a moment: a
  // second tap must not say yes to something that has only just come under the thumb.
  appUi.settling += 1;
  freshApplication(body);
  setTimeout(() => {
    appUi.settling -= 1;
    applyApplicationButtons();
  }, APPLICATION_SETTLE_MS);
  return true;
}

// Reload the list, whose rows are then new ones, and keep what is open on its row.
async function reloadRows() {
  await loadJobs().catch(() => {});
  const was = selectedJob;
  const now = was && sameRowNow(was);
  if (!now) return;
  selectedJob = now;
  for (const ui of [appUi, kitUi, prepUi]) if (ui.job === was) ui.job = now;
  if (STATES.includes(now.status_canonical)) els.reportStatus.value = now.status_canonical;
}

// A send is followed to its end even once its card is put away: the list says how it went.
function watchApplication(job, task, view) {
  const here = () => view === appUi.view;
  appUi.watching = task;
  applyApplicationButtons();
  let steps = 0;
  let last = null;
  const say = () => {
    if (!here()) return;
    showTaskProgress(appUi.progress, last, appUi.card.state === "code" ? APPLICATION_WAITS
      : (t) => APPLICATION_RUNS[task.doing](t, steps > 0));
  };
  const show = (t) => {
    // Each step of a send changes what the card is for: the employer's site wants the
    // code it emailed them, or has been given it.
    const reached = t && t.steps ? t.steps.length : steps;
    if (reached > steps && task.doing === "send") {
      const before = steps;
      codeStep(here(), view, !before).then((read) => {
        if (!read) steps = before;       // so the next look tries again
        say();
      });
    }
    steps = reached;
    last = t;
    say();
  };
  show({ steps: [], elapsed: 0 });
  appInView(appUi.progress);
  const over = async (text, kind) => {
    if (here()) {
      appUi.watching = null;
      show(null);
      sayApplication(text, kind);
    }
    if (task.doing === "send") await reloadRows();
    if (!here()) return;
    appUi.mine.clear();
    if (!await loadApplication(appUi.job, view)) return applyApplicationButtons();   // which has said why
    if (text && appUi.card.why === text) sayApplication("", "");       // the card says it
    appInView(appUi.panel.firstChild);
  };
  const goesOn = "It goes on without this page. Open the application again to see how it ended.";
  watchTask(task.id, {
    watchMs: APPLICATION_WATCH_MS,
    current: () => here() || task.doing === "send",
    progress: show,
    done: () => over("", ""),
    failed: (error) => over(error || "Something went wrong. The card says whether anything was sent.", "error"),
    stop: (text, kind) => {
      if (!here()) return;
      appUi.watching = null;
      show(null);
      sayApplication(appUi.card.state === "code" ? text.replace(goesOn, "It still waits for your code: reload this page to enter it.") : text, kind);
      applyApplicationButtons();
    },
    said: {
      signedOut: `${SIGNED_OUT} ${goesOn}`,
      unreachable: `Lost contact with the board. ${goesOn}`,
      lostTrack: "Lost track of this one: the server may have restarted. Open the application again to see where it stands.",
      deadline: `This is taking far longer than it should, so the page stopped watching. ${goesOn}`,
    },
  });
}

// Read again what a send's new step has changed: the card, or the list when that is put
// away. False when it couldn't be. A card that was opened after that step (`first`, the
// first look at its task) is as it is already, and they may have begun to type there.
async function codeStep(here, view, first) {
  if (!here) await reloadRows();
  if (!here || (first && appUi.card.state === "code")) return true;
  if (!await loadApplication(appUi.job, view)) return false;
  sayApplication("", "");
  appInView(appUi.panel.firstChild);
  return true;
}

// ── drawing it ──

function applyApplicationButtons() {
  const busy = Boolean(appUi.sending || appUi.watching || appUi.settling);
  for (const { el, whileEditing, whileRunning } of appUi.buttons) {
    el.disabled = (busy && !(whileRunning && !appUi.sending && !appUi.settling)) || (appUi.editing > 0 && !whileEditing);
  }
  if (appUi.unsaved) appUi.unsaved.hidden = appUi.editing === 0;
}

// A button of the card. Off while a request or a run is out, and while an answer is
// being changed and isn't saved: what is on the screen would not be what is sent.
function appButton(label, onClick, opts = {}) {
  const b = kitEl("button", opts.primary ? "primary" : "", label);
  b.type = "button";
  b.addEventListener("click", onClick);
  appUi.buttons.push({ el: b, whileEditing: opts.whileEditing, whileRunning: opts.whileRunning });
  return b;
}

function appRow(...parts) {
  const row = kitEl("div", "kit-row");
  for (const part of parts.filter(Boolean)) row.appendChild(part);
  return row;
}

const APPLICATION_HEADS = {
  "": "Not started", "open": "Not finished", "ready": "Waiting for your OK", "approved": "Approved", "sending": "Being sent",
  "code": "Needs the code from your email", "applied": "Sent ✓", "unconfirmed": "May have been sent", "by hand": "Yours to do by hand",
};

function showApplication(card) {
  appUi.card = card;
  appUi.buttons = [];
  appUi.editing = 0;
  const panel = appUi.panel;
  panel.textContent = "";
  const head = kitEl("div", "kit-head");
  head.appendChild(kitEl("strong", "", "✍ Application"));
  head.appendChild(kitEl("span", "hint", card.state === "open" && card.waiting && !card.refused ? "Needs your answers"
    : card.state === "approved" && byAuto(card) || autoSends(card) ? GOES : APPLICATION_HEADS[card.state] || card.state));
  panel.appendChild(head);
  if (card.stopped) {
    panel.appendChild(kitEl("p", "kit-warn", "Applications are stopped. Switch them back on at the top of the board."));
  }
  if (card.closed) panel.appendChild(kitEl("p", "kit-warn", "The posting has closed, so there is nothing to apply to any more."));
  if (card.why) panel.appendChild(kitEl("p", "kit-warn", card.why));
  if (card.last) panel.appendChild(kitEl("p", "hint", `What became of ${byAuto(card) ? "Auto's last try" : "your last yes"}: ${card.last}`));
  panel.appendChild(appUi.progress);
  panel.appendChild(appUi.msg);
  const draw = { "": drawNothingYet, "open": drawOpen, "ready": drawReady, "approved": drawApproved, "sending": drawSending,
                 "code": drawCode, "applied": drawApplied, "unconfirmed": drawUnconfirmed, "by hand": drawByHand }[card.state];
  if (draw) draw(card, panel);
  applyApplicationButtons();
  tagApplication(card);
  if (card.task && !(appUi.watching && appUi.watching.id === card.task.id)) {
    watchApplication(appUi.job, card.task, appUi.view);
  }
}

// Auto sends this one, now or once something is over, and it needs no yes of theirs.
const autoSends = (card) => card.state === "ready" && !card.stopped && !card.refused && Boolean(card.auto && (card.auto.goes || card.auto.later));

// The list goes by the row, so it is told what the card has just learned.
function tagApplication(card) {
  const held = (card.state === "ready" && card.why) || (card.state === "approved" && !card.task && !card.held);
  const elsewhere = card.state === "code" && !card.task && !card.held;      // this job's other row is the one to open
  const tag = elsewhere || (card.state === "ready" && card.listed === false) ? ""
    : held ? "not sent" : APPLICATION_TAGS[card.state] && card.listed !== false ? card.state : "";
  const goes = tag === "ready" && autoSends(card);
  if ((appUi.job.application || "") === tag && Boolean(appUi.job.application_goes) === goes) return;
  Object.assign(appUi.job, { application: tag, application_goes: goes });
  render();
}

function appFacts(card, panel) {
  const job = appUi.job;
  for (const part of kitFacts({ ...card, role: job.role, company: job.company })) panel.appendChild(part);
}

// Whose form it is, in the form's own words, with the way to it. The link is to look,
// since one sent there too would be a second application.
function appForm(card, panel) {
  const section = kitSection("The form");
  section.appendChild(kitEl("p", "", [card.title, card.company, card.place].filter(Boolean).join(" · ")));
  const href = httpUrl(card.url);
  if (href) {
    const a = kitEl("a", "", "See it on the employer's site ↗ (don't send it there)");
    a.href = href;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    section.appendChild(a);
  }
  panel.appendChild(section);
}

function startButton(label, primary, extra) {
  return appButton(label, () => runApplication("start", extra), { primary });
}

function kitButton() {
  return appButton("📋 Open the apply kit", () => openKit(appUi.job), { whileRunning: true });
}

// The board's own status write, as the kit's: Undo is the status box at the top.
function statusButton(status, label, said) {
  return appButton(label, async () => {
    const { job, view } = appUi;
    const done = await changeStatus(job, status);
    if (job === selectedJob && done) els.reportStatus.value = status;
    if (view !== appUi.view) return;
    await loadApplication(job, view);
    sayApplication(done ? said : "Nothing was saved. The message at the top of the page says why.", done ? "ok" : "error");
  });
}

function skipButton(card) {
  return card.status !== "Evaluated" ? null
    : statusButton("SKIP", "✕ Skip this role", card.sent_at ? "Skipped." : "Skipped. Nothing is sent for it.");
}

function drawNothingYet(card, panel) {
  appFacts(card, panel);
  if (card.elsewhere) {
    panel.appendChild(kitEl("p", "", `This is the same job as role ${card.elsewhere} on your board, and its application is there.`));
    const other = JOBS.find((j) => String(j.num) === String(card.elsewhere));
    if (other) panel.appendChild(appRow(appButton("Open it", async () => {
      await openReport(other);
      if (selectedJob === other && appUi.job !== other) openApplication(other);
    })));
    return;
  }
  const f = applicationFeature();
  const missing = card.refused || (f && f.available === false ? f.message : "");
  if (missing) {
    panel.appendChild(kitEl("p", "kit-warn", missing));
    panel.appendChild(appRow(kitButton()));
    return;
  }
  panel.appendChild(appRow(startButton("Fill in the form", true)));
  panel.appendChild(kitEl("p", "hint",
    "This reads the employer's form, brings the role's apply kit up to date and fills the form in. It takes a few minutes "
    + "and can use your AI key. Nothing is sent: you look it over here first, and it goes only when you approve it."));
  if (!card.hidden_check) {
    panel.appendChild(kitEl("p", "hint",
      "Many forms check for bots out of sight. Your settings leave those to you. " + (hostedMode()
        ? "To have them sent from here, ask whoever runs this server."
        : "applications: hidden_check: send, in your search settings, lets them be sent from here.")));
  }
}

// ── questions ──

// One question, and what can be done about it. `card.state` decides what its value is:
// once the form is filled in, the one that is sent.
function appQuestion(card, item) {
  const box = kitEl("div", "kit-question");
  showAppQuestion(card, box, item);
  return box;
}

const APP_NEEDS = ["needed", "draft"];
const appUnreadTag = (card) => `Written by AI, ${card.sent_at ? "sent without your reading it" : "not read by you"}`;

// What of it that is, before anything else, and what to do about it.
function appUnread(card, panel) {
  const texts = card.items.filter((item) => item.unread && item.kind !== "file").length;
  const parts = card.files.filter((file) => file.unread).map((file) => (file.which === "cover" ? "the cover letter" : "your résumé"));
  if (texts) parts.push(texts === 1 ? "an answer" : `${texts} answers`);
  if (!parts.length) return;
  const last = parts.pop();
  panel.appendChild(kitEl("p", "kit-warn", `${appUnreadTag(card)}: ${parts.length ? `${parts.join(", ")} and ` : ""}${last}. Marked below. `
    + (card.sent_at ? "Read it before you talk to them." : "A mark goes once you change that answer, or approve the application yourself.")));
}

function showAppQuestion(card, box, item) {
  box.textContent = "";
  if (box.editing) {
    box.editing = false;
    appUi.editing -= 1;
  }
  box.said = kitEl("p", "kit-warn", "");
  box.said.hidden = true;
  box.appendChild(box.said);
  const line = kitEl("div", "application-line");
  const words = kitEl("div", "application-words");
  const label = kitEl("strong", "", item.label + (item.required ? " *" : ""));
  if (item.state === "draft") label.appendChild(kitEl("span", "kit-tag kit-unapproved", "Not approved"));
  if (item.unread) label.appendChild(kitEl("span", "kit-tag kit-unapproved", appUnreadTag(card)));
  words.appendChild(label);
  line.appendChild(words);
  box.appendChild(line);
  if (item.after) words.appendChild(kitEl("p", "hint", `About: ${item.after}`));
  if (item.hint) words.appendChild(kitEl("p", "hint", item.hint));
  const value = item.shown || (item.shown === undefined ? item.answer : "");
  // A box to tick under a heading of its own: what they would be saying yes to.
  const [only] = item.options.length === 1 ? item.options : [];
  if (only && item.state && ![item.label, value].includes(only)) words.appendChild(kitEl("div", "kit-answer-text", only));
  if (value) words.appendChild(kitEl("div", "kit-answer-text", value));
  else if (item.state === "blank") words.appendChild(kitEl("div", "hint", "Left blank"));
  if ((item.state === "draft" || item.unread && !item.changed) && item.basis) box.appendChild(kitEl("p", "hint", `From your profile: “${item.basis}”`));
  if (item.changed) {
    box.appendChild(kitEl("p", "kit-warn",
      "Your answer to this has changed since the form was filled in. Fill it in again to use the new one."));
  }
  if (item.source && value && !item.changed) box.appendChild(kitEl("p", "hint", "From My answers. A change here is for this application alone."));
  if (item.near) box.appendChild(kitEl("p", "hint", item.near.text || "You can answer this once for every form, in My answers."));
  else if (APP_NEEDS.includes(item.state) && item.note) box.appendChild(kitEl("p", "hint", item.note));
  if (item.fixed) box.appendChild(kitEl("p", "hint", item.fixed));
  if (!appCanChange(card) || item.fixed || item.self_id || item.state === "stops") return;
  const save = (answer) => saveAppAnswer(card, box, item, answer);
  const edit = appButton(value ? "✎ Edit" : "✎ Answer", () => editAppQuestion(card, box, item), { whileEditing: true });
  if (!APP_NEEDS.includes(item.state)) {
    line.appendChild(edit);
    return;
  }
  // One tap where the form gives them a line to tick, or two or three things to say.
  const said = item.state === "needed" && item.options.length <= 3 && item.options.every((o) => o.length <= 60)
    && (item.kind === "choice" || item.options.length === 1) ? item.options : [];
  const quick = said.map((option) => appButton(said.length === 1 ? "☑ Tick this" : option, () => save(option),
                                               { whileEditing: true }));
  if (item.state === "draft") quick.push(appButton("✓ Approve", () => save(item.answer), { whileEditing: true }));
  if (!said.length) quick.push(edit);
  if (!item.required) quick.push(appButton("Leave it blank", () => save(""), { whileEditing: true }));
  box.appendChild(appRow(...quick));
}

function appCanChange(card) {
  return card.state === "open" || card.state === "ready";
}

function editAppQuestion(card, box, item) {
  showAppQuestion({ ...card, state: "" }, box, { ...item, shown: "", answer: "", state: "", basis: "", changed: false });
  box.editing = true;
  appUi.editing += 1;
  const read = kitField(box, { ...item, answer: item.answer || item.shown || "" });
  const row = kitEl("div", "kit-row");
  row.appendChild(appButton("Save", () => {
    if (read().trim()) return saveAppAnswer(card, box, item, read());
    box.said.textContent = item.options.length ? "Choose an answer first." : "Write an answer first.";
    box.said.hidden = false;
  }, { primary: true, whileEditing: true }));
  if (!item.required && item.state !== "blank") {
    row.appendChild(appButton("Leave it blank", () => saveAppAnswer(card, box, item, ""), { whileEditing: true }));
  }
  row.appendChild(appButton("Cancel", () => {
    showAppQuestion(card, box, item);
    editCancelled();
  }, { whileEditing: true }));
  box.appendChild(row);
  applyApplicationButtons();
}

async function saveAppAnswer(card, box, item, answer) {
  if (appUi.editing > (box.editing ? 1 : 0)) {
    box.said.textContent = "Save or cancel the other answer you are changing first.";
    box.said.hidden = false;
    return;
  }
  await changeApplication("answer", { id: item.id, question: item.label, answer }, (sentence) => {
    box.said.textContent = `Not saved. ${sentence}`;
    box.said.hidden = false;
  });
}

// The form's questions, in its order. The ones that are theirs to answer come first, with
// the rest folded away, and stay where they are once answered: the next one must not
// slide under a thumb that is still tapping.
function appQuestions(card, panel) {
  const items = card.items.filter((item) => !item.self_id);
  const needed = items.filter((item) => APP_NEEDS.includes(item.state));
  for (const item of needed) appUi.mine.add(item.id);
  const mine = card.state === "open" ? items.filter((item) => appUi.mine.has(item.id)) : [];
  if (mine.length) {
    const section = kitSection(!needed.length ? "Your answers"
      : needed.length === 1 ? "One question needs you" : `${needed.length} questions need you`);
    const often = items.filter((item) => item.near && !item.near.text).length;
    if (often) {
      section.appendChild(appRow(kitEl("span", "hint", often === 1 ? "One of this form's questions is asked on form after form."
        : `${often} of this form's questions are asked on form after form.`),
                                 appButton("🗂 Answer once, in My answers", () => openAnswers(), { whileRunning: true })));
    }
    for (const item of mine) section.appendChild(appQuestion(card, item));
    panel.appendChild(section);
  }
  const rest = items.filter((item) => !mine.includes(item));
  if (rest.length) {
    const section = kitSection(card.state === "open" ? "" : card.sent_at ? appWhatWent(card) : "What is sent");
    let into = section;
    if (card.state === "open") {
      into = kitEl("details", "");
      into.open = !mine.length;
      into.appendChild(kitEl("summary", "", `The other ${rest.length === 1 ? "question" : `${rest.length} questions`}`));
      section.appendChild(into);
    }
    for (const item of rest) into.appendChild(appQuestion(card, item));
    panel.appendChild(section);
  }
  appSelfId(card, panel);
}

// Self-identification is left blank unless the person chooses to have it answered. Their
// answers are kept for every form, so they can be changed or taken back here too.
function appSelfId(card, panel) {
  const items = card.items.filter((item) => item.self_id);
  if (!items.length) return;
  const section = kitSection("Self-identification");
  for (const item of items) {
    const value = item.shown === undefined ? item.answer : item.shown;
    const line = kitEl("div", "");
    line.appendChild(kitEl("span", "", `${item.label}${item.required ? " *" : ""}: `));
    line.appendChild(kitEl("span", value ? "" : "hint", value || (item.required ? "the form insists on an answer" : "left blank")));
    section.appendChild(line);
    if (item.changed) section.appendChild(kitEl("p", "kit-warn", "You have changed this since the form was filled in."));
  }
  if (appCanChange(card) || card.only_self_id) {
    const row = appRow(appButton(items.some((i) => i.answer) ? "✎ Change these" : "Answer them instead",
                                 () => editSelfId(card, section, items), { whileEditing: true }));
    section.appendChild(row);
  }
  panel.appendChild(section);
}

function editSelfId(card, section, items) {
  section.textContent = "";
  section.appendChild(kitEl("h4", "", "Self-identification"));
  section.appendChild(kitEl("p", "hint",
    "Your answers are kept with your applications, never shown to an AI, and filled in on every form that asks the same. "
    + (hostedMode() ? "They stay on this server and in its backups, where whoever runs it could read them. " : "")
    + "Declining is an answer too. Leave one empty to have it left blank."));
  appUi.editing += 1;
  const said = kitEl("p", "kit-warn", "");
  said.hidden = true;
  const reads = items.map((item) => {
    const box = kitEl("div", "kit-question");
    box.appendChild(kitEl("strong", "", item.label));
    if (item.hint) box.appendChild(kitEl("p", "hint", item.hint));
    const read = kitField(box, item);
    section.appendChild(box);
    return [item.id, read];
  });
  section.appendChild(said);
  section.appendChild(appRow(
    appButton("Save", () => {
      if (appUi.editing > 1) {
        said.textContent = "Save or cancel the other answer you are changing first.";
        said.hidden = false;
        return;
      }
      changeApplication("self-id", { answers: Object.fromEntries(reads.map(([id, read]) => [id, read()])) }, (sentence) => {
        said.textContent = `Not saved. ${sentence}`;
        said.hidden = false;
      });
    }, { primary: true, whileEditing: true }),
    appButton("Cancel", () => {
      if (appUi.editing === 1) {
        showApplication(card);
        return editCancelled();
      }
      said.textContent = "Save or cancel the other answer you are changing first.";
      said.hidden = false;
    }, { whileEditing: true })));
  applyApplicationButtons();
}

// ── what they say yes to ──

// Each line whole, with a yes of its own. One already agreed to stays where it is, so
// the next one's button never moves under a thumb.
function appAsks(card, panel) {
  const lines = (why, title, yes) => {
    const asks = card.asks.filter((ask) => ask.why === why);
    if (!asks.length) return;
    const section = kitSection(title);
    for (const ask of asks) {
      const box = kitEl("div", "kit-question");
      box.appendChild(kitEl("div", "kit-answer-text", ask.text));
      box.appendChild(ask.agreed ? kitEl("div", "kit-good", ask.usual ? "✓ Accepted for you, as you chose in My answers" : "✓ You said yes to this")
        : appRow(appButton(yes, () => changeApplication("agree", { text: ask.text }))));
      section.appendChild(box);
    }
    panel.appendChild(section);
  };
  lines("first", "Check this first", "Yes, go on");
  lines("agree", "Sending the form means you agree to this", "Yes, I agree");
}

function appFiles(card, panel) {
  if (!card.files.length) return;
  const section = kitSection("Files that go with it");
  if (card.outdated) {
    section.appendChild(kitEl("p", "kit-warn",
      "Your résumé, letter or profile has changed since these went in. Start again to use the new ones."));
  }
  for (const file of card.files) {
    const row = appRow(kitEl("span", "", `${file.label}: ${file.name}`), file.unread ? kitEl("span", "kit-tag kit-unapproved", appUnreadTag(card)) : null,
                       appLink(file.url, "⬇ Download"));
    section.appendChild(row);
    if (file.note) section.appendChild(kitEl("p", "kit-warn", file.note));
    if (file.text) section.appendChild(kitEl("div", "kit-letter", file.text));
  }
  panel.appendChild(section);
}

function appLink(url, label) {
  if (typeof url !== "string" || !url.startsWith("/api/application/file/")) return null;
  const a = kitEl("a", "kit-download", label);
  a.href = url;
  a.setAttribute("download", "");
  return a;
}

function appPicture(url, title) {
  if (typeof url !== "string" || !url.startsWith("/api/application/file/")) return null;
  const section = kitSection(title);
  const a = kitEl("a", "");
  a.href = url;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  const img = kitEl("img", "application-picture");
  img.src = url;
  img.alt = title;
  a.appendChild(img);
  section.appendChild(a);
  section.appendChild(kitEl("p", "hint", "Tap it to see all of it."));
  return section;
}

// ── each state ──

function appUnsaved(panel) {
  appUi.unsaved = kitEl("p", "kit-warn", "You are changing an answer. Save or cancel it first.");
  appUi.unsaved.hidden = true;
  panel.appendChild(appUi.unsaved);
}

function startAgain(card) {
  return card.refused ? null : startButton(card.own_resume ? "↻ Start again with the apply kit" : "↻ Start again with the kit as it is now", false);
}

function drawOpen(card, panel) {
  appFacts(card, panel);
  if (card.refused) {
    panel.appendChild(kitEl("p", "kit-warn", card.refused));
    panel.appendChild(appRow(kitButton(), skipButton(card)));
    return;
  }
  if (!card.kit) {                  // the form was read, and the rest was cut short
    if (!card.why && !card.task) {
      panel.appendChild(kitEl("p", "", card.parked ? "As many applications as may wait for you already do, so this one was left for later. "
        + "You can carry on with it now." : "This one isn't ready yet: the daily run may still be at it, or it was cut short. "
        + "Nothing was sent. If it looks the same in an hour, carry on from here."));
    }
    panel.appendChild(appRow(startButton("Carry on", true), skipButton(card)));
    return;
  }
  appForm(card, panel);
  appAsks(card, panel);
  appQuestions(card, panel);
  appFiles(card, panel);
  const section = kitSection("When that's done");
  appUnsaved(section);
  if (card.waiting) section.appendChild(kitEl("p", "hint", "Answer what is waiting for you above, then the form can be filled in."));
  else section.appendChild(appRow(appButton("Fill in the form", () => runApplication("fill"), { primary: true })));
  section.appendChild(appRow(startAgain(card), skipButton(card)));
  if (card.auto.later) section.appendChild(appRow(takeBackButton()));
  section.appendChild(kitEl("p", "hint", card.auto.daily ? "Once nothing in it needs you, the next daily run fills it in. It then goes by itself, or waits for your yes. If you fill it in here, you approve it yourself."
    : card.auto.later ? "Once it is filled in it goes by itself, unless something in it needs you."
    : "Nothing is sent until you have looked it over and approved it."));
  panel.appendChild(section);
}

function byAuto(card) {
  return card.by === "auto";
}

// "at about 14:00", or "on Wednesday 2 December at about 09:00" when that isn't today.
function appWhen(iso) {
  const at = new Date(iso);
  const day = at.toDateString() === new Date().toDateString() ? ""
    : `on ${at.toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "long" }).replace(",", "")} `;
  return `${day}at about ${at.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" })}`;
}

// What Auto makes of one that is filled in, and the way to keep it back, before anything
// else on the card: they may be here because a message said that it goes. Whether it goes
// without them.
function appAuto(card, panel) {
  const { goes, why, later } = card.auto;
  if (card.stopped || card.refused || !(goes || why)) return false;
  panel.appendChild(kitEl("p", "", goes ? `It goes by itself ${appWhen(goes)}. Look it over below.`
    : `${later ? "It goes by itself, but not yet." : "It waits for your yes."} ${why}`));
  if (goes || later) panel.appendChild(appRow(takeBackButton()));
  return Boolean(goes || later);
}

function drawReady(card, panel) {
  const goes = appAuto(card, panel);
  appUnread(card, panel);
  appFacts(card, panel);
  appForm(card, panel);
  appAsks(card, panel);
  appQuestions(card, panel);
  appFiles(card, panel);
  const picture = appPicture(card.pictures.filled, "The form, filled in");
  if (picture) {
    if (card.later) picture.appendChild(kitEl("p", "hint", "Your files and city go in as it is sent, so the picture doesn't show them."));
    panel.appendChild(picture);
  }
  const section = kitSection("Send it?");
  appUnsaved(section);
  if (card.check) {
    section.appendChild(kitEl("p", "hint",
      "This form checks for bots out of sight. The employer's site may email you a code first, which you enter here within "
      + "a few minutes. If it stops it in any other way, the rest is yours by hand."));
  }
  if (card.refused) section.appendChild(kitEl("p", "kit-warn", card.refused));
  const changed = card.items.some((item) => item.changed);
  if (changed) section.appendChild(appRow(appButton("↻ Fill it in again", () => runApplication("fill"))));
  if (!card.refused && !card.stopped) {
    section.appendChild(appRow(appButton(goes ? "Send it now" : "Approve and send", () => runApplication("send", { shown: card.shown }),
                                         { primary: true })));
    section.appendChild(kitEl("p", "hint", "This sends exactly what is above, once." + appToday(card)));
  }
  section.appendChild(appRow(startAgain(card), skipButton(card)));
  panel.appendChild(section);
}

function appToday(card) {
  return typeof card.per_day === "number" ? ` ${card.sent_today} of ${card.per_day} sent today.` : "";
}

function takeBackButton() {
  return appButton("Don't send this one", async () => {
    if (await changeApplication("withdraw", {})) sayApplication("It isn't sent.", "ok");
  }, { whileRunning: true });
}

function drawApproved(card, panel) {
  const waiting = Boolean(card.task);
  panel.appendChild(kitEl("p", "", byAuto(card)
    ? waiting ? "It is about to go by itself." : "It was about to go by itself, and the board isn't sending it: it was restarted, say."
    : waiting ? "You approved it, and it goes as soon as it is its turn."
      : "You approved it, and the board isn't sending it: it was restarted, say. If you sent it from a terminal just now, leave it be."));
  panel.appendChild(appRow(waiting || card.refused || card.stopped ? null
    : appButton("Send it now", () => runApplication("send", { shown: card.shown }), { primary: true }), takeBackButton()));
  if (card.refused) panel.appendChild(kitEl("p", "kit-warn", card.refused));
  appForm(card, panel);
  appAsks(card, panel);
  appQuestions(card, panel);
  appFiles(card, panel);
}

function drawSending(card, panel) {
  panel.appendChild(kitEl("p", "", "The form is with the employer's site now, so it can't be called back."));
  appForm(card, panel);
}

// The employer's site asks for a code to know that a person is there, so it is theirs to
// fetch from their email and enter: nothing here reads it for them.
function drawCode(card, panel) {
  const { to, length, until, wrong } = card.code;
  panel.appendChild(kitEl("p", wrong ? "kit-warn" : "", wrong
    ? "The employer's site didn't take that code. Check it against the email and try again."
    : "It isn't sent yet. The employer's site wants to know that a person is sending it, so it has emailed a code to "
      + `${to || "the address on your application"}.`));
  if (!card.task) {
    panel.appendChild(kitEl("p", "", card.held ? "Enter it in the terminal you sent this from."
      : "It is being sent from this job's other row in the list. Enter it there."));
    return appForm(card, panel);
  }
  const said = kitEl("p", "kit-warn", "");
  said.hidden = true;
  const field = kitEl("input", "kit-field application-code");
  Object.assign(field, { type: "text", autocomplete: "one-time-code", autocapitalize: "off", spellcheck: false, placeholder: `${length} letters and digits` });
  field.setAttribute("aria-label", "The code from your email");
  const give = async (code) => {
    const given = await changeApplication("code", { code }, (sentence) => {
      said.textContent = sentence;
      said.hidden = false;
    });
    if (given) appUi.progress.hidden = true;     // it says it waits, until the next look
  };
  const enter = () => {
    if (field.value.trim()) return give(field.value);
    said.textContent = "Enter the code first.";
    said.hidden = false;
  };
  field.addEventListener("keydown", (e) => { if (e.key === "Enter" && !appUi.sending) enter(); });
  panel.appendChild(field);
  panel.appendChild(said);
  panel.appendChild(appRow(appButton("Send it with this code", enter, { primary: true, whileRunning: true }),
                           appButton("I'll finish it by hand", () => give(""), { whileRunning: true })));
  const time = new Date(until).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  panel.appendChild(kitEl("p", "hint", `The form is held open until ${time}. ${wrong
    ? "After that it is yours to finish by hand." : "After that you can start it again, or apply by hand."}`));
  appForm(card, panel);
}

function appWhatWent(card) {
  return card.wanted_code ? "What was filled in" : "What was sent";
}

// What went, folded away, and the last page the employer's site showed.
function appSent(card, panel) {
  appUnread(card, panel);
  const picture = appPicture(card.pictures.sent, "The employer's site afterwards");
  if (picture) panel.appendChild(picture);
  const details = kitEl("details", "");
  details.appendChild(kitEl("summary", "", appWhatWent(card)));
  appForm(card, details);
  appAsks(card, details);
  appQuestions(card, details);
  appFiles(card, details);
  const form = appPicture(card.pictures.filled, "The form, filled in");
  if (form) details.appendChild(form);
  panel.appendChild(details);
}

function appliedButton() {
  return statusButton("Applied", "✓ Mark Applied", "Marked Applied.");
}

function drawApplied(card, panel) {
  panel.appendChild(kitEl("p", "kit-good",
    `Sent ${byAuto(card) ? "by itself " : ""}on ${card.sent_at.slice(0, 10)}. The employer's confirmation page came up.`));
  if (card.status === "Evaluated") {
    panel.appendChild(kitEl("p", "", "The board still shows this role as Evaluated."));
    panel.appendChild(appRow(appliedButton()));
  }
  appSent(card, panel);
}

function drawUnconfirmed(card, panel) {
  panel.appendChild(kitEl("p", "", (byAuto(card) ? `It went by itself on ${card.sent_at.slice(0, 10)}. ` : "")
    + "The employer's site didn't confirm it. Look for their email before you do anything else. It isn't sent again from here."));
  panel.appendChild(appRow(card.status === "Evaluated" ? appliedButton() : null, skipButton(card)));
  appSent(card, panel);
}

function drawByHand(card, panel) {
  appFacts(card, panel);
  if (card.only_self_id) appSelfId(card, panel);
  if (card.wanted_code && !card.refused && !card.closed) {
    panel.appendChild(kitEl("p", "", "The employer's site turned it away, as it wants to know that a person is sending it. "
      + "If you try again, it emails you a new code, and you enter it here. Nothing is sent before you approve it."));
  } else if (!card.again) {
    panel.appendChild(kitEl("p", "", "It isn't sent again from here. Apply by hand, with the role's apply kit."));
  }
  panel.appendChild(appRow(kitButton(),
    card.again && !card.refused ? startButton("Try again", card.wanted_code && !card.closed, { again: true }) : null, skipButton(card)));
  if (card.refused) panel.appendChild(kitEl("p", "kit-warn", card.refused));
  if (card.sent_at) appSent(card, panel);
}

appUi.btn.addEventListener("click", () => toggleApplication());
appUi.stop.addEventListener("click", () => pressStopSwitch());
