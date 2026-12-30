// Reads and fills in one job application form, inside its page. Used by
// form_runner.py, which passes `site` (its Site.dom) and calls one function at a
// time. It makes no request, stores nothing, and never presses a button.
//
// A question is {key, kind, label, hint, required, many, max, options, lookup,
// disabled}. kind: text | choice (radio, checkbox, <select>) | list (a box that
// opens a list) | file | secret (a password) | unknown (drawn by the page's own
// code, and nothing here can answer it). `lookup` is a list that fetches its choices:
// `options` is then only the first of them, or null.
(site) => {
  const norm = (s) => (s || "").normalize("NFKC").replace(/\s+/g, " ").trim();
  const words = (el) => norm(el && (el.innerText ?? el.textContent));
  const label = (el) => words(el).replace(/\s*\*+$/, "");
  const byIds = (ids) => (ids || "").split(/\s+/).map((id) => id && document.getElementById(id)).filter(Boolean);
  const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
  const until = async (test, ms) => {
    for (const end = performance.now() + ms; ;) {
      const got = test();
      if (got) return got;
      if (performance.now() > end) return null;
      await sleep(25);
    }
  };
  const form = () => document.querySelector(site.form);

  // Whether a person could see it: a form's trap for robots is a box that is
  // transparent, tiny, off the page, or inside something with no height.
  const seen = (el) => {
    if (!el || !el.checkVisibility({ opacityProperty: true, visibilityProperty: true })) return false;
    const r = el.getBoundingClientRect(), page = document.documentElement;
    if (r.width < 8 || r.height < 8) return false;
    if (r.right + scrollX <= 0 || r.bottom + scrollY <= 0 || r.left + scrollX >= Math.max(page.scrollWidth, page.clientWidth)) return false;
    for (let up = el.parentElement; up && up !== document.body; up = up.parentElement) {
      const box = up.getBoundingClientRect();
      if ((box.width < 2 || box.height < 2) && getComputedStyle(up).overflow !== "visible") return false;
    }
    return true;
  };

  const isList = (el) => el.getAttribute("role") === "combobox" || el.getAttribute("aria-autocomplete") === "list";
  const listBox = (el) => el.closest('[class*="control"]') || el.parentElement;
  const labelFor = (el) =>
    label(byIds(el.getAttribute("aria-labelledby"))[0]) || label(el.labels && el.labels[0]) ||
    norm(el.getAttribute("aria-label")) || norm(el.getAttribute("placeholder"));
  // A list does not point to its description, which then has the list's own id.
  const hintFor = (el) => [...new Set([...byIds(el.getAttribute("aria-describedby")), ...byIds(`${el.id}-description`)])]
    .filter((d) => !/(error|placeholder|live-region)$/.test(d.id)).map(words).filter(Boolean).join(" ");
  const starred = (el) => /\*$/.test(words(el));

  const DRAWN = ["checkbox", "radio", "switch", "slider", "spinbutton", "textbox", "combobox"].map((r) => `[role="${r}"]`).join() + ",[contenteditable]";
  const found = () => {
    const root = form(), out = [], taken = new Map(), groups = new Map();
    if (!root) return out;
    const add = (q, els) => {
      const n = (taken.get(q.key) || 0) + 1;
      taken.set(q.key, n);
      out.push({ q: { hint: "", many: false, max: 0, options: null, lookup: false, disabled: false, ...q, key: n > 1 ? `${q.key}#${n}` : q.key }, els });
    };
    for (const el of root.querySelectorAll(`input,select,textarea,${DRAWN},${site.files}`)) {
      if (el.matches(site.files)) {
        const named = byIds(el.getAttribute("aria-labelledby"))[0];
        if (seen(el)) add({ key: (el.getAttribute("aria-labelledby") || "").replace(/^upload-label-/, ""), kind: "file", label: label(named),
          required: el.getAttribute("aria-required") === "true" || starred(named) }, [el]);
        continue;
      }
      if (el.closest(site.files) || el.getAttribute("aria-hidden") === "true" || el.matches(site.code)) continue;
      if (!el.matches("input,select,textarea")) {
        const named = labelFor(el) || words(el);
        if (seen(el)) add({ key: el.id || `(${named})`, kind: "unknown", label: named, required: true }, [el]);
        continue;
      }
      const type = (el.type || "").toLowerCase();
      if (["hidden", "submit", "button", "image", "reset"].includes(type)) continue;
      if (type === "radio" || type === "checkbox") {
        const own = el.labels && el.labels[0];
        if (!seen(el) && !seen(own)) continue;
        const name = el.name || el.id;
        if (groups.has(name)) { groups.get(name).push(el); continue; }
        const els = [el], around = el.closest("fieldset,[role=group],[role=radiogroup]");
        groups.set(name, els);
        const title = around && (around.querySelector("legend") || byIds(around.getAttribute("aria-labelledby"))[0]);
        add({ key: name, kind: "choice", label: label(title), many: type === "checkbox", hint: hintFor(el),
          required: el.required || el.getAttribute("aria-required") === "true" || (around && around.getAttribute("aria-required") === "true") || starred(title) }, els);
        continue;
      }
      const list = isList(el);
      const own = byIds(el.getAttribute("aria-labelledby"))[0] || (el.labels && el.labels[0]);
      if (!seen(list ? listBox(el) : el) && !seen(own)) continue;
      const q = { key: el.id || el.name || `(${labelFor(el)})`, label: labelFor(el), hint: hintFor(el), disabled: !!el.disabled,
        required: !!el.required || el.getAttribute("aria-required") === "true" || starred(own) };
      if (list) add({ ...q, kind: "list", lookup: el.matches(site.lookups) }, [el]);
      else if (el.tagName === "SELECT") add({ ...q, kind: "choice", many: el.multiple }, [el]);
      else if (type === "file") add({ ...q, kind: "file" }, [el]);
      else if (type === "password") add({ ...q, kind: "secret" }, [el]);
      else add({ ...q, kind: "text", max: el.maxLength > 0 ? el.maxLength : 0 }, [el]);
    }
    for (const { q, els } of out) {
      if (q.kind !== "choice") continue;
      if (els[0].tagName === "SELECT") q.options = [...els[0].options].filter((o) => o.value && !o.disabled).map((o) => norm(o.text));
      else { q.options = els.map((e) => label(e.labels && e.labels[0])); q.disabled = els.every((e) => e.disabled); }
    }
    return out;
  };
  const one = (key) => found().find((f) => f.q.key === key);

  // ── lists ────────────────────────────────────────────────────────────────
  // Down and up, as a key goes: some lists open on the one and some on the other.
  const press = (el, key, keyCode) => ["keydown", "keyup"].forEach((e) =>
    el.dispatchEvent(new KeyboardEvent(e, { key, code: key, keyCode, which: keyCode, bubbles: true, cancelable: true })));
  const isOpen = (el) => el.getAttribute("aria-expanded") === "true";
  const choices = (el) => {
    const box = byIds(el.getAttribute("aria-controls") || el.getAttribute("aria-owns"))[0] ||
      document.querySelector(`[id="react-select-${CSS.escape(el.id)}-listbox"]`);
    return box ? [...box.querySelectorAll('[role="option"]')] : [];
  };
  const open = async (el) => {
    el.focus();
    if (!isOpen(el)) press(el, "ArrowDown", 40);
    return !!(await until(() => isOpen(el), 800));
  };
  const close = async (el) => {
    if (isOpen(el)) press(el, "Escape", 27);
    el.blur();
    await until(() => !isOpen(el), 400);
  };
  // What the list shows as chosen, never what is typed in the box: text typed
  // there and not chosen is not an answer.
  const MANY = '[class*="multi-value__label"]', ONE = '[class*="single-value"]';
  const shows = (el) => {
    const many = [...listBox(el).querySelectorAll(MANY)];
    return (many.length ? many : [...listBox(el).querySelectorAll(ONE)]).map(words);
  };
  // What it holds. A list may show a choice in fewer words ("+1" for a country),
  // so it is opened and asked which one is selected.
  const chosen = async (el) => {
    const shown = shows(el);
    if (!shown.length || listBox(el).querySelector(MANY)) return shown;
    await open(el);
    const marked = choices(el).filter((o) => o.getAttribute("aria-selected") === "true").map(words);
    await close(el);
    return marked.length ? marked : shown;
  };
  const type = (el, value) => {
    const proto = el.tagName === "TEXTAREA" ? HTMLTextAreaElement : HTMLInputElement;
    Object.getOwnPropertyDescriptor(proto.prototype, "value").set.call(el, value);
    el.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: value }));
  };
  // The one choice in the open list that reads as one of `wanted`, pressed.
  const choose = async (el, wanted, wait) => {
    const match = () => choices(el).filter((o) => wanted.includes(words(o)));
    if (!(await until(() => match().length, wait))) return "no_option";
    if (match().length > 1) return "two_options";
    const before = shows(el).length, many = match()[0].closest('[role="listbox"]')?.getAttribute("aria-multiselectable") === "true";
    match()[0].click();
    return (await until(() => shows(el).length > (many ? before : 0), 1500)) ? null : "not_held";
  };

  const fillers = {
    text: async ({ els: [el] }, { text }) => {
      if (el.maxLength > 0 && text.length > el.maxLength) return "too_long";
      // Greenhouse drops an extension as it sends, and the box still shows it.
      if (el.type === "tel" && /[^\d\s().+-]/.test(text)) return "not_held";
      el.focus();
      type(el, text);
      el.dispatchEvent(new Event("change", { bubbles: true }));
      el.blur();
      return null;
    },
    list: async ({ els: [el] }, { pick, find, accept }) => {
      let why = null;
      if (find) {
        await open(el);                          // first: some look nothing up while closed
        type(el, find);
        why = await choose(el, accept, 8000);
      } else {
        for (const wanted of pick) {
          if (shows(el).includes(wanted)) continue;
          if (!(await open(el))) { why = "no_option"; break; }
          if ((why = await choose(el, [wanted], 5000))) break;
        }
      }
      await close(el);
      return why;
    },
    choice: async ({ els }, { pick }) => {
      if (els[0].tagName === "SELECT") {
        const options = [...els[0].options];
        for (const wanted of pick) if (options.filter((o) => norm(o.text) === wanted).length !== 1) return "no_option";
        options.forEach((o) => { o.selected = pick.includes(norm(o.text)); });
        ["input", "change"].forEach((e) => els[0].dispatchEvent(new Event(e, { bubbles: true })));
        return null;
      }
      const named = els.map((e) => label(e.labels && e.labels[0]));
      for (const wanted of pick) if (named.filter((n) => n === wanted).length !== 1) return "no_option";
      els.forEach((e, i) => { if (e.checked !== pick.includes(named[i]) && (e.type === "checkbox" || !e.checked)) e.click(); });
      return null;
    },
    file: async ({ q, els: [el] }, { file }) => {
      const input = el.matches("input") ? el : el.querySelector('input[type="file"]');
      if (!input) return "not_supported";
      const kinds = (input.accept || "").split(",").map((s) => s.trim().toLowerCase()).filter((s) => s.startsWith("."));
      if (kinds.length && !kinds.some((k) => file.name.toLowerCase().endsWith(k))) return "file_type";
      const bytes = Uint8Array.from(atob(file.data), (c) => c.charCodeAt(0));
      const list = new DataTransfer();
      list.items.add(new File([bytes], file.name, { type: file.type }));
      input.files = list.files;
      ["input", "change"].forEach((e) => input.dispatchEvent(new Event(e, { bubbles: true })));
      // Up to a minute for the upload; the group then shows the file's name.
      const done = await until(() => { const now = one(q.key); return now && fileNames(now.els[0]).includes(norm(file.name)); }, 60000);
      return done ? null : "upload";
    },
  };

  // None while a file is still on its way.
  const fileNames = (el) => (el.matches("input") ? [...el.files].map((f) => norm(f.name))
    : el.querySelector('[role="progressbar"]') ? [] : [words(el.querySelector(site.fileName))].filter(Boolean));
  const held = async ({ q, els }) => {
    const el = els[0];
    if (q.kind === "list") return chosen(el);
    if (q.kind === "file") return fileNames(el);
    if (q.kind === "choice") return el.tagName === "SELECT" ? [...el.selectedOptions].filter((o) => o.value).map((o) => norm(o.text))
      : els.filter((e) => e.checked).map((e) => label(e.labels && e.labels[0]));
    if (q.kind === "secret") return [];
    return (el.value || "").trim() ? [el.value] : [];
  };

  // The boxes for a code sent by email, a letter to each. They are no question of the
  // form's: `signs` says they are there.
  const codeBoxes = () => [...document.querySelectorAll(site.code)].filter(seen);

  // ── what the page is showing ─────────────────────────────────────────────
  const CHECK = /recaptcha|hcaptcha|turnstile|challenges\.cloudflare|arkoselabs|funcaptcha|captcha-delivery|px-cloud|perimeterx/i;
  const CODE = /(security|verification|one[- ]time|confirmation) (code|pin)|\botp\b/i;
  const signs = () => {
    const frames = [...document.querySelectorAll("iframe")].filter((f) => CHECK.test(f.src));
    const boxes = [...document.querySelectorAll("input")].filter(seen);
    return {
      // An invisible reCAPTCHA keeps a badge on the page; that is not a challenge.
      check: frames.some((f) => seen(f) && !/size=invisible/.test(f.src)),
      hidden: frames.length > 0 || [...document.scripts].some((s) => CHECK.test(s.src)) || !!document.querySelector(".grecaptcha-badge"),
      code: boxes.some((b) => b.autocomplete === "one-time-code" || /^security-input/.test(b.id) ||
        CODE.test(labelFor(b)) || CODE.test(words((b.closest("fieldset") || b).querySelector("legend")))),
      login: boxes.some((b) => b.type === "password"),
      errors: found().filter(({ els: [el] }) => byIds(el.getAttribute("aria-errormessage") || `${el.id}-error`).some(words) ||
        el.getAttribute("aria-invalid") === "true").map(({ q }) => q.label || q.options?.[0] || q.key),
    };
  };

  return {
    // The questions, and the lists' own choices, read by opening each one.
    read: async (keys) => {
      const out = [];
      for (const { q, els } of found()) {
        if (keys && !keys.includes(q.key)) continue;
        if (q.kind === "list" && !q.disabled) {
          if (await open(els[0])) {
            const box = (await until(() => choices(els[0]).length, 1500)) ? choices(els[0]) : [];
            if (box.length) {
              q.options = box.map(words);
              q.many = box[0].closest('[role="listbox"]')?.getAttribute("aria-multiselectable") === "true";
            }
          }
          await close(els[0]);
        }
        out.push(q);
      }
      return out;
    },
    keys: () => found().map(({ q }) => q),
    fill: async (key, answer) => {
      const at = one(key);
      if (!at) return "gone";
      return at.q.disabled ? "disabled" : fillers[at.q.kind] ? fillers[at.q.kind](at, answer) : "not_supported";
    },
    held: async () => {
      const out = {};
      for (const f of found()) out[f.q.key] = await held(f);
      return out;
    },
    signs,
    codeLength: () => codeBoxes().length,
    enterCode: (code) => {
      [...code].forEach((letter, i) => type(codeBoxes()[i], letter));
      return codeBoxes().map((b) => b.value).join("") === code;
    },
    // Everything the form and the posting say, for noticing a change. Being asked for a
    // code is none.
    words: () => [form(), ...document.querySelectorAll(site.posting)].map((el) => {
      const asked = el && el.querySelector(site.codeBlock);
      return asked ? norm(words(el).replace(words(asked), "")) : words(el);
    }),
    ready: () => !!form(),
  };
}
