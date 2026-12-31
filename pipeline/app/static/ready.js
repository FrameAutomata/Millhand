// ── How much is kept ready ───────────────────────────────────────────────────
// The line above the Ready list: how many roles the daily run keeps ready, from which
// score and how many at one employer (/api/ready; pipeline/packets.py goes by it), and
// the small form that changes it. Loaded before app.js, whose helpers it uses only once
// the list is shown.

const readyUi = {
  bar: document.getElementById("ready-bar"),
  now: null,          // the settings as the board has them, when that is known
  asked: false,
  form: null,         // while it is open
};

// From render(), so the list is on the page already; asked for each time it is opened.
// Where no daily run gets roles ready there is nothing to set.
function showReadyBar() {
  if (view !== "ready" || !CAPS.packets) readyUi.asked = false;
  else if (!readyUi.asked) {
    readyUi.asked = true;
    askReady().then(() => { if (!readyUi.form) drawReadyLine(); render(); }).catch(() => {});     // the list does without
  }
  readyUi.bar.hidden = view !== "ready" || !CAPS.packets || !(readyUi.now || readyUi.form);
}

async function askReady(options) {
  const resp = await kitFetch("/api/ready", options);
  const body = (await resp.json().catch(() => null)) || {};
  if (!resp.ok) throw new (resp.status >= 500 ? KitUnreached : Error)(kitRefusal(resp, body));
  readyUi.now = body;
  return body;
}

function readyScore(score) {
  return Number.isInteger(score) ? score.toFixed(1) : String(score);
}

function readyWords({ limit, min_score, per_employer }) {
  return (limit === null ? `The daily run gets every role ready that scored ${readyScore(min_score)} or more`
    : `The daily run keeps up to ${limit} role${limit === 1 ? "" : "s"} ready, scored ${readyScore(min_score)} or more`)
    + (per_employer === null ? "." : `, at most ${per_employer} at one employer.`);
}

function drawReadyLine(saved) {
  readyUi.form = null;
  readyUi.bar.textContent = "";
  const row = kitEl("div", "kit-row");
  const change = kitEl("button", "", "Change");
  change.type = "button";
  change.onclick = () => drawReadyForm();
  row.append(kitEl("span", "hint", readyWords(readyUi.now)), change);
  if (saved) row.appendChild(kitEl("span", "kit-good", "✓ Saved. The next daily run goes by it."));
  readyUi.bar.appendChild(row);
  return change;
}

// How many roles that score lets in as the board stands, before the most at one employer.
function readyCount(score) {
  return JOBS.filter((j) => j.status_canonical === "Evaluated" && j.score_value !== null && j.score_value >= score
    && !gated(j) && !skipTagged(j) && !j.never_apply && !j.sent_already).length;
}

function drawReadyForm() {
  const { now } = readyUi;
  const form = readyUi.form = kitEl("form", "answers-fact");
  form.autocomplete = "off";
  form.unsure = [];
  const reads = {};
  // The browser counts the steps from the lowest, and takes no score between two of them.
  const tenths = [now.lowest, now.min_score].every((score) => Number.isInteger(score * 10));
  for (const [name, words, least, step, most] of [
    ["limit", "Most to keep ready (leave empty for no limit)", 1, 1, 500],
    ["min_score", "Only roles scored at least", now.lowest, tenths ? 0.1 : "any", 5],
    ["per_employer", "Most at one employer, counting those you applied to (leave empty for no limit)", 1, 1, 100]]) {
    const input = kitEl("input", "kit-field");
    Object.assign(input, { type: "number", min: least, max: most, step, value: now[name] === null ? "" : String(now[name]) });
    const label = kitEl("label", "");
    label.append(kitEl("span", "hint", words), input);
    form.appendChild(label);
    // What a number field can't read is empty as well, and empty means no limit.
    reads[name] = () => (input.validity && input.validity.badInput ? "" : input.value.trim() ? Number(input.value) : null);
  }
  const count = kitEl("p", "", "");
  form.oninput = () => {
    const n = readyCount(Number(reads.min_score()) || 0);
    count.textContent = n === 1 ? "1 role you could still apply to scores that much now." : `${n} roles you could still apply to score that much now.`;
  };
  form.oninput();
  form.appendChild(count);
  const hint = (words) => form.appendChild(kitEl("p", "hint", words));
  hint("AI writes a résumé and a cover letter for each one, on your key, and again for all of them when your profile changes.");
  hint("One run works for about 2 hours, best scores first, and the next one carries on. Many roles can take a few days.");
  if (CAPS.auto) hint("Auto sends only what is got ready, so it goes by this score and this number at one employer too. "
    + "Those already filled in at an employer still go.");
  if (!appUi.stop.hidden) {
    hint(now.places === null ? "Filled-in forms that wait for your yes are counted on their own, up to "
        + (now.forms === now.limit ? "the same number." : `${now.forms} now and the same number once you save.`)
      : `No more than ${now.places} filled-in form${now.places === 1 ? " waits" : "s wait"} for your yes at once: your search settings say so (per_day).`);
  }
  const said = kitEl("p", "kit-warn", "");
  said.hidden = true;
  said.setAttribute("role", "alert");
  const save = kitEl("button", "primary", "Save");
  save.type = "submit";
  const cancel = kitEl("button", "", "Cancel");
  cancel.type = "button";
  cancel.onclick = async () => {
    if (!readyUi.now) await askReady().catch(() => null);        // the form stays until it is known what the board has
    if (readyUi.now && readyUi.form === form) drawReadyLine().focus();
  };
  const row = kitEl("div", "kit-row");
  row.append(save, cancel);
  form.append(said, row);
  form.onsubmit = (e) => {
    e.preventDefault();
    // A limit that is only this server's own is kept as theirs, so that the forms go by it too.
    // And what the board holds of a field whose save got no answer isn't known.
    const changed = Object.entries(reads).map(([name, read]) => [name, read()]).filter(([name, value]) => value !== now[name]
      || name === "limit" && now.places === null && value !== now.forms || form.unsure.includes(name));
    saveReady(form, Object.fromEntries(changed), said);
  };
  readyUi.bar.textContent = "";
  readyUi.bar.appendChild(form);
  form.querySelector("input").focus();
}

async function saveReady(form, changes, said) {
  const parts = [...form.querySelectorAll("button, input")];
  for (const part of parts) part.disabled = true;
  said.hidden = true;
  // The keyboard goes back to where it was, unless they have gone on to something else.
  const lost = () => !document.activeElement || document.activeElement === document.body;
  const saved = () => {
    const change = drawReadyLine(true);
    if (lost()) change.focus();
  };
  try {
    await askReady({
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ changes }),
    });
    saved();
  } catch (e) {
    let words = `Not saved. ${e.message || e}`;
    if (e instanceof KitUnreached) {             // the answer may be all that was lost: ask what it holds now
      const now = await askReady().catch(() => null);
      const has = ([name, value]) => now[name] === value && (name !== "limit" || now.places !== null || now.forms === value);
      if (now && Object.entries(changes).every(has)) return void saved();
      if (!now) {
        form.unsure.push(...Object.keys(changes));
        readyUi.now = null;
        words = `It isn't known whether that was saved. ${e.message || e} Cancel shows what the board has, once it answers.`;
      }
    }
    said.textContent = words;
    said.hidden = false;
    for (const part of parts) part.disabled = false;
    if (lost()) parts.find((part) => part.type === "submit").focus();
  }
}
