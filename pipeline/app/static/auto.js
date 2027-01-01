// ── Auto ─────────────────────────────────────────────────────────────────────
// Applications that go without a tap: the switch, the limits, and what went
// (/api/auto; pipeline/auto_apply.py decides which and when, and the board's server
// sends them). Off until the person switches it on here. Loaded before app.js, whose
// helpers it uses only once something is pressed.
//
// One Save for all of it, and only what was changed is sent, so a page that has been
// open for long undoes nothing.

const autoUi = {
  btn: document.getElementById("auto-btn"),
  modal: document.getElementById("auto-modal"),
  title: document.getElementById("auto-title"),
  body: document.getElementById("auto-body"),
  form: null,         // form.dirty while it holds something unsaved
};

// Where no form can be filled in there is nothing to send, as with the switch beside it.
function applyAutoFeature() {
  autoUi.btn.hidden = appUi.stop.hidden;
  autoUi.btn.textContent = CAPS.auto ? "Auto: on" : "Auto: off";
}

async function askAuto(options) {
  const resp = await kitFetch("/api/auto", options);
  const body = (await resp.json().catch(() => null)) || {};
  if (!resp.ok) throw new (resp.status >= 500 ? KitUnreached : Error)(kitRefusal(resp, body));   // a proxy gave up waiting, say
  CAPS.auto = body.settings.on;
  applyAutoFeature();
  return body;
}

async function openAuto() {
  if (!autoUi.modal.hidden) return;
  const opening = autoUi.opening = {};         // an answer to an earlier opening is not drawn over this one
  autoUi.modal.hidden = false;
  autoUi.title.focus();
  autoUi.form = null;
  autoUi.body.textContent = "";
  autoUi.body.appendChild(kitEl("p", "hint", "Opening it…"));
  try {
    const auto = await askAuto();
    if (auto.sent.some((one) => !rowOfSent(one))) await reloadRows();       // sent since this page was opened, say
    if (autoUi.opening === opening && !autoUi.modal.hidden) drawAuto(auto);
  } catch (e) {
    if (autoUi.opening !== opening) return;
    autoUi.body.textContent = "";
    autoUi.body.appendChild(kitEl("p", "kit-warn", String(e.message || e)));
  }
}

// Whether it closed: what is typed and not saved is asked about first.
function closeAuto() {
  if (autoUi.form && autoUi.form.dirty && !autoUi.form.saving && !confirm("Close without saving what you changed?")) return false;
  autoUi.modal.hidden = true;
  autoUi.form = null;
  autoUi.btn.focus();
  rereadApplication();            // whose card says whether it goes by itself
  return true;
}

function drawAuto(auto, saved) {
  const { body } = autoUi;
  body.textContent = "";
  body.appendChild(kitEl("p", "hint",
    "Auto sends an application by itself when nothing in it needs you. " + (auto.settings.ai_writing
      ? "It uses your profile, your usual answers and answers you approved, and what an AI wrote for the role. "
      : "It uses only your profile, your usual answers and answers you approved, with your own résumé. ") + "Anything else waits for you, as now."));
  body.appendChild(autoForm(auto, saved));
  body.appendChild(autoNow(auto));
  if ((auto.goes || []).length) body.appendChild(autoSent(auto.goes, "Ready to go by itself"));
  if (auto.sent.length) body.appendChild(autoSent(auto.sent, "Sent by itself in the last 7 days"));
}

function autoForm(auto, saved) {
  const form = kitEl("form", "answers-fact");
  form.autocomplete = "off";
  autoUi.form = form;
  const { settings } = auto;
  const reads = {};
  const label = (words, input) => {
    const box = kitEl("label", "");
    box.append(kitEl("span", "hint", words), input);
    return box;
  };
  const number = (value, step, most) => {
    const input = kitEl("input", "kit-field");
    Object.assign(input, { type: "number", min: 0, max: most, step, value: String(value) });
    return [input, () => (input.value.trim() ? Number(input.value) : null)];
  };

  const on = kitEl("input", "");
  Object.assign(on, { type: "checkbox", checked: settings.on });
  const tick = kitEl("label", "kit-tick");
  tick.append(on, kitEl("strong", "", "Send applications by itself"));
  form.appendChild(tick);
  reads.on = () => on.checked;
  for (const [name, words, step, most] of [
    ["hold_minutes", "Minutes to wait before sending (0 sends at once)", 1, 10080], ["per_day", "Most in a day", 1, 50],
    ["per_week", "Most in 7 days", 1, 200], ["min_score", "Only roles scored at least", 0.1, 5]]) {
    const [input, read] = number(settings[name], step, most);
    form.appendChild(label(words, input));
    reads[name] = read;
  }
  const [from, readFrom] = number(settings.hours[0], 1, 24);
  const [to, readTo] = number(settings.hours[1], 1, 24);
  from.setAttribute("aria-label", "From this hour");
  to.setAttribute("aria-label", "Until this hour");
  const hours = kitEl("div", "kit-row");
  hours.append(kitEl("span", "", "Only between"), from, kitEl("span", "", "and"), to,
               kitEl("span", "", `o'clock (the board's clock says ${auto.clock})`));
  form.appendChild(hours);
  reads.hours = () => [readFrom(), readTo()];
  const ai = kitEl("input", "");
  Object.assign(ai, { type: "checkbox", checked: settings.ai_writing });
  const risk = kitEl("label", "kit-tick");
  risk.append(ai, kitEl("span", "", "Also send what an AI wrote, without my reading it first"));
  form.appendChild(risk);
  for (const words of [
    "That is a résumé made for the role, a cover letter and answers to the form's own questions. They may use only what your profile "
      + "says, and a second request to the AI checks them against it. It can still miss something, such as “led” where you helped, and it goes out in your name.",
    "Questions about work permission, pay, where and when you can work, and who you are aren't for the AI. Those come from My answers, "
      + "or wait for you, and the check turns down an answer to one that slips through. An answer that comes to a No waits for you too.",
    "Those that still have to be filled in go too, after the next daily run. Ones that wait for your yes stay yours to approve.",
    `Each one costs 4 or 5 requests to ${hostedMode() ? "this board's" : "your"} AI.`]) form.appendChild(kitEl("p", "hint", words));
  reads.ai_writing = () => ai.checked;
  const never = kitEl("textarea", "kit-field");
  Object.assign(never, { rows: 3, value: settings.never.join("\n") });
  if (auto.listed) {
    form.appendChild(kitEl("p", "", `Never sent to: ${auto.listed.join(", ") || "nobody yet"}.`));
    form.appendChild(kitEl("p", "hint", hostedMode() ? "Whoever runs this server can change this list." : "Change this list in your search settings (never_apply)."));
  }
  form.appendChild(label("Also never (one a line)", never));
  form.appendChild(kitEl("p", "hint", "Both lists count for every application, whether or not Auto is on."));
  reads.never = () => [...new Set(never.value.split("\n").map((name) => name.trim()).filter(Boolean))];

  const said = kitEl("p", "kit-warn", "");
  said.hidden = true;
  said.setAttribute("role", "alert");
  const save = kitEl("button", "primary", "Save");
  save.type = "submit";
  const state = kitEl("span", saved ? "kit-good" : "hint", saved ? "✓ Saved" : "");
  const row = kitEl("div", "kit-row");
  row.append(save, state);
  form.append(said, row);
  form.oninput = () => {
    form.dirty = true;
    state.className = "hint";
    state.textContent = "Not saved yet";
  };
  form.onsubmit = (e) => {
    e.preventDefault();
    const changed = Object.entries(reads).map(([name, read]) => [name, read()])
      .filter(([name, value]) => JSON.stringify(value) !== JSON.stringify(settings[name]));
    saveAuto(form, Object.fromEntries(changed), said, settings.never);
  };
  return form;
}

async function saveAuto(form, changes, said, never) {
  const parts = [...form.querySelectorAll("button, input, textarea")];
  for (const part of parts) part.disabled = true;        // nothing typed now would be kept
  said.hidden = true;
  form.dirty = form.saving = true;                       // until it is known to be saved
  try {
    if (changes.never) {                                 // another window may have added a name since this was drawn
      const now = (await askAuto()).settings.never;
      changes.never = [...now.filter((name) => changes.never.includes(name) || !never.includes(name)),
                       ...changes.never.filter((name) => !now.includes(name) && !never.includes(name))];
    }
    const auto = await askAuto({
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ changes }),
    });
    if (autoUi.form !== form) return savedElsewhere(auto);
    drawAuto(auto, true);
  } catch (e) {
    let words = `Not saved. ${e.message || e}`;
    if (e instanceof KitUnreached) {                     // the answer may be all that was lost: ask what it holds now
      const now = await askAuto().catch(() => null);
      if (now && Object.entries(changes).every(([name, value]) => JSON.stringify(now.settings[name]) === JSON.stringify(value))) {
        if (autoUi.form !== form) return savedElsewhere(now);
        drawAuto(now, true);
        autoUi.form.querySelector("button.primary").focus();
        return;
      }
      if (!now) words = `It isn't known whether that was saved. ${e.message || e} Then open Auto again to see.`;
    }
    said.textContent = words;
    said.hidden = false;
    for (const part of parts) part.disabled = false;
    form.saving = false;
    if (autoUi.form !== form) return showAction(`Auto: ${words}`, "error");
  }
  autoUi.form.querySelector("button.primary").focus();
}

// It was closed meanwhile, and may be open again, showing how it was or about to.
function savedElsewhere(auto) {
  if (!autoUi.modal.hidden && !(autoUi.form && autoUi.form.dirty)) {
    autoUi.opening = null;                       // what an opening asked for before this is older
    drawAuto(auto);
  }
  showAction("Auto: saved.", "ok");
}

// How much of the limits is used, and each thing that keeps applications from going or
// the person from hearing about them, where it is so.
function autoNow(auto) {
  const box = kitEl("section", "answers-fact");
  box.appendChild(kitEl("h3", "", "Now"));
  const { settings, look } = auto;
  if (auto.today !== null) {
    box.appendChild(kitEl("p", "", `Today ${auto.today} of ${auto.day_limit}. Last 7 days ${auto.week} of ${settings.per_week}. `
      + "The ones you sent yourself count too."));
    if (auto.day_limit < settings.per_day) box.appendChild(kitEl("p", "hint", `Your search settings allow no more than ${auto.day_limit} in a day.`));
  }
  if (auto.going !== null) {
    box.appendChild(kitEl("p", "", auto.going === 0 ? "None is ready to go by itself. The daily run gets them ready." : auto.going === 1 ? "One is ready and goes by itself."
      : `${auto.going} are ready and go by themselves.`));
  }
  const warn = (text) => box.appendChild(kitEl("p", "kit-warn", text));
  if (auto.unread) {
    box.appendChild(kitEl("p", "", auto.unread === 1 ? "One that is filled in has AI writing you haven't read, so it waits for you."
      : `${auto.unread} that are filled in have AI writing you haven't read, so they wait for you.`));
  }
  if (auto.halted) warn(settings.on ? `It is waiting. ${auto.halted}` : auto.halted);
  else if (settings.on && look.wrong) warn(`It couldn't send at its last look (${look.at.slice(11, 16)}). ${look.wrong}`);
  if (settings.on && auto.prepares === false) {
    warn("Your search settings leave filling in forms to you, so none will be got ready. " + (hostedMode()
      ? "To have them got ready here, ask whoever runs this server."
      : "applications: prepare: true, in your search settings, lets the daily run do it."));
  }
  if (settings.on && settings.ai_writing && auto.no_ai) warn(`Nothing can be written by AI here. ${auto.no_ai}`);
  if (settings.on && !auto.resume) warn("Your own résumé wasn't found, so none will be got ready to go by itself.");
  if (auto.hidden_check === false) {
    warn("Most forms check for bots out of sight, and your settings leave those to you, so few go by themselves. " + (hostedMode()
      ? "To have them sent from here, ask whoever runs this server."
      : "applications: hidden_check: send, in your search settings, lets them be sent from here."));
  }
  if (!auto.messages) {
    warn("No Discord message is set up, so you won't hear when one is about to go, or when an employer's site emails you a code. "
      + "The code has to be entered here within a few minutes.");
  }
  if (!auto.pushes) {
    warn("This board doesn't tell your other copies by itself that a role was applied to. Press Push, so nobody applies again from there."
      + (hostedMode() ? "" : " PUSH_ON_REFRESH=true, in .env, makes every Refresh do it."));
  }
  box.appendChild(kitEl("p", "hint",
    "It sends only while this board is running. Switch it on in one place only: two copies don't know what the other has sent."));
  return box;
}

function rowOfSent(one) {
  return JOBS.find((j) => j.application_ref === one.ref && j.report_num);
}

function autoSent(sent, title) {
  const box = kitEl("section", "answers-fact");
  box.appendChild(kitEl("h3", "", title));
  for (const one of sent) {
    const job = rowOfSent(one);                          // none: its role is gone from the board
    const item = kitEl(job ? "button" : "p", "auto-sent", `${one.company} · ${one.role}`);
    if (one.at) item.appendChild(kitEl("span", "hint", ` ${/^\d/.test(one.at) ? one.at.slice(0, 16).replace("T", " ") : one.at}`
      + (one.state === "unconfirmed" ? " (not confirmed)" : "") + (one.ai ? " (with AI writing you hadn't read)" : "")));
    if (job) {
      item.type = "button";
      item.addEventListener("click", () => { if (closeAuto()) openRoleAndCard(job); });
    }
    box.appendChild(item);
  }
  return box;
}

autoUi.btn.addEventListener("click", () => openAuto());
document.getElementById("auto-close").addEventListener("click", () => closeAuto());
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !autoUi.modal.hidden) closeAuto();
});
