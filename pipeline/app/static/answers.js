// ── My answers ───────────────────────────────────────────────────────────────
// What form after form asks, answered once (/api/usual-answers; the questions and
// their choices come from pipeline/usual_answers.py and pipeline/apply_form.py, so
// this page only draws them). Loaded before app.js, whose helpers it uses only once
// something is pressed.
//
// Each question has a Save of its own, and nothing counts until it is pressed: what
// is offered from the profile is only in the box. Saving one draws again only the
// boxes nobody is writing in.

const answersUi = {
  btn: document.getElementById("answers-btn"),
  modal: document.getElementById("answers-modal"),
  title: document.getElementById("answers-title"),
  body: document.getElementById("answers-body"),
  boxes: new Map(),   // fact id -> its box; box.dirty while it holds something unsaved
};

async function openAnswers() {
  if (!answersUi.modal.hidden) return;
  answersUi.modal.hidden = false;
  answersUi.title.focus();
  answersUi.boxes.clear();
  answersUi.body.textContent = "";
  answersUi.body.appendChild(kitEl("p", "hint", "Opening your answers…"));
  try {
    const resp = await kitFetch("/api/usual-answers");
    const body = (await resp.json().catch(() => null)) || {};
    if (!resp.ok) throw new Error(kitRefusal(resp, body));
    drawAnswers(body);
  } catch (e) {
    answersUi.body.textContent = "";
    answersUi.body.appendChild(kitEl("p", "kit-warn", String(e.message || e)));
  }
}

// Whether it closed: what is typed and not saved is asked about first.
function closeAnswers() {
  const unsaved = [...answersUi.boxes.values()].some((box) => box.dirty);
  if (unsaved && !confirm("Close without saving what you changed?")) return false;
  answersUi.modal.hidden = true;
  answersUi.boxes.clear();
  answersUi.btn.focus();
  rereadQuestions();
  return true;
}

// The form or the kit that is open may need less of them now. A kit is left alone while
// an answer in it is being written.
function rereadQuestions() {
  rereadApplication();
  if (kitUi.job && !kitUi.watching && !kitUi.starting && !kitUi.panel.querySelector(".kit-field, .kit-tick")) loadKit(kitUi.job, kitUi.view);
}

function drawAnswers(answers) {
  const { body, boxes } = answersUi;
  if (!boxes.size) {
    body.textContent = "";
    body.appendChild(kitEl("p", "hint",
      "Forms ask these again and again. Answer once, and every form that asks gets your answer. "
      + "One you leave empty is asked on each form."));
  }
  const place = (id, draw, ...about) => {
    let box = boxes.get(id);
    if (!box) {
      box = kitEl("form", "answers-fact");
      box.autocomplete = "off";
      boxes.set(id, box);
      body.appendChild(box);
    }
    if (!box.dirty) draw(box, ...about);
  };
  for (const fact of answers.facts) place(fact.id, drawFact, fact);
  place("about", drawAboutYou, answers.about);
}

function drawFact(box, fact) {
  startBox(box, fact.ask, fact.note);
  if (fact.first) return box.appendChild(kitEl("p", "hint", fact.first));
  const was = fact.value || fact.suggested || {};
  const reads = fact.fields.map((field) => [field.name, answerField(box, field, was[field.name])]);
  if (fact.suggested) box.appendChild(kitEl("p", "hint", "This is from your setup. Save it if it's right."));
  // With the country it asked about, which another tab may have changed since.
  endBox(box, fact.id, () => ({ ...Object.fromEntries(reads.map(([name, read]) => [name, read()])), ...(fact.in ? { in: fact.in } : {}) }),
         fact.value);
}

function drawAboutYou(box, items) {
  startBox(box, "About you",
    "Some employers ask these for their diversity records. Only you answer them: they are never guessed, never shown to an AI "
    + "and never in a message. " + (hostedMode() ? "They stay on this server and in its backups, where whoever runs it could read them. " : "")
    + "Leave any of them empty.");
  const reads = items.map((item) => [item, answerField(box, { ...item, label: item.ask, kind: "choice" }, item.value)]);
  // Only what was changed here, or an answer they have since taken back elsewhere would return.
  const changed = () => reads.filter(([item, read]) => read() !== item.value).map(([item, read]) => [item.name, read()]);
  endBox(box, "about", () => Object.fromEntries(changed()), items.some((item) => item.value));
}

function startBox(box, title, note) {
  box.textContent = "";
  box.appendChild(kitEl("h3", "", title));
  if (note) box.appendChild(kitEl("p", "hint", note));
}

function endBox(box, id, read, saved) {
  const said = kitEl("p", "kit-warn", "");
  said.hidden = true;
  said.setAttribute("role", "alert");
  const row = kitEl("div", "kit-row");
  const button = (label, kind, press) => {
    const b = kitEl("button", kind, label);
    b.type = kind ? "submit" : "button";
    if (press) b.addEventListener("click", press);
    row.appendChild(b);
    return b;
  };
  const state = kitEl("span", saved ? "kit-good" : "hint", saved ? "✓ Saved" : "");
  const save = (value) => saveAnswer(box, id, value, said);
  button("Save", "primary");
  if (saved && id !== "about") button("Clear", "", () => save(null));
  row.appendChild(state);
  box.append(said, row);
  box.onsubmit = (e) => {
    e.preventDefault();
    save(read());
  };
  box.oninput = () => {
    box.dirty = true;
    state.className = "hint";
    state.textContent = "Not saved yet";
  };
}

function answerField(box, field, value) {
  const label = kitEl("label", field.kind === "tick" ? "kit-tick" : "");
  if (field.kind === "tick") {
    const tick = kitEl("input", "");
    tick.type = "checkbox";
    tick.checked = value === true;
    label.append(tick, kitEl("span", "", field.label));
    box.appendChild(label);
    return () => tick.checked;
  }
  if (field.label) label.appendChild(kitEl("span", "hint", field.label + (field.need === false ? " (optional)" : "")));
  const input = kitEl(field.kind === "choice" ? "select" : field.kind === "long" ? "textarea" : "input", "kit-field");
  for (const [v, words] of field.kind === "choice" ? [["", "Choose…"], ...field.choices] : []) {
    const option = kitEl("option", "", words);
    option.value = v;
    input.appendChild(option);
  }
  if (field.kind === "long") input.rows = 3;
  input.value = value || "";
  if (!field.label) input.setAttribute("aria-label", box.querySelector("h3").textContent);
  label.appendChild(input);
  box.appendChild(label);
  return () => input.value;
}

async function saveAnswer(box, fact, value, said) {
  const open = () => answersUi.boxes.get(fact) === box;
  const parts = [...box.querySelectorAll("button, input, select, textarea")];
  const here = box.contains(document.activeElement);
  for (const part of parts) part.disabled = true;        // nothing typed now would be kept
  said.hidden = true;
  box.dirty = true;                                      // until it is known to be saved
  try {
    const resp = await kitFetch("/api/usual-answers", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ fact, value }),
    });
    const body = (await resp.json().catch(() => null)) || {};
    if (!resp.ok) throw new Error(kitRefusal(resp, body));
    if (!open()) return rereadQuestions();               // closed meanwhile
    box.dirty = false;
    drawAnswers(body);
  } catch (e) {
    said.textContent = `Not saved. ${e.message || e}`;
    said.hidden = false;
    for (const part of parts) part.disabled = false;
    if (!open()) for (const say of [showAction, sayApplication]) say(`My answers: not saved. ${e.message || e}`, "error");
  }
  if (here && open()) box.querySelector("button.primary").focus();
}

answersUi.btn.addEventListener("click", () => openAnswers());
document.getElementById("answers-close").addEventListener("click", () => closeAnswers());
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !answersUi.modal.hidden) closeAnswers();
});
