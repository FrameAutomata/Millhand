"""The page's half of a hosted board's mode: what /api/capabilities says to hide
must reach the element meant, stay hidden whatever else the page re-renders, and
the Add-Job form must send what the server reads. Most of these read app.js,
index.html and styles.css as text — each guard holds a name that two files must
agree on and nothing else checks. The Add-Job readiness rules are behaviour,
not names, so `TestAddJobReadiness` runs app.js's own functions under node
against a stub DOM, and skips where node is absent."""

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from pipeline.app import server  # noqa: E402

STATIC = Path(__file__).resolve().parent.parent / "pipeline" / "app" / "static"


def _js() -> str:
    return (STATIC / "app.js").read_text(encoding="utf-8")


def _page_ids() -> set[str]:
    return set(re.findall(r'\bid="([^"]+)"', (STATIC / "index.html").read_text(encoding="utf-8")))


def _js_const(name: str) -> str:
    return next(line for line in _js().splitlines() if line.startswith(f"const {name} "))


def _js_function(name: str, js: str | None = None) -> str:
    """A top-level function's source. app.js closes each one with a `}` at
    column 0, and nested ones are indented, so the first such line ends it."""
    js = _js() if js is None else js
    m = re.search(rf"^(?:async )?function {re.escape(name)}\(", js, re.M)
    assert m, f"app.js has no top-level function {name}"
    return js[m.start():js.index("\n}\n", m.start()) + 2]


class _Elements(HTMLParser):
    """Each id in index.html: its attributes and the (tag, id) chain above it."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
            "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.stack: list[tuple[str, str | None]] = []
        self.attrs: dict[str, dict] = {}
        self.ancestors: dict[str, list[tuple[str, str | None]]] = {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if a.get("id"):
            self.attrs[a["id"]] = a
            self.ancestors[a["id"]] = list(self.stack)
        if tag not in self.VOID:
            self.stack.append((tag, a.get("id")))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return


def _page() -> _Elements:
    parser = _Elements()
    parser.feed((STATIC / "index.html").read_text(encoding="utf-8"))
    return parser


class TestTheHideClassIsOneNothingUndoes:
    """applyMode hides with a class because the page sets `hidden` itself on some
    of the same controls (the Push count, the template-update check), so the
    attribute would bring back a control the server said cannot work here."""

    def test_the_class_app_js_adds_is_the_rule_styles_css_hides(self):
        name = re.search(r'"([^"]+)"', _js_const("MODE_OFF")).group(1)
        css = (STATIC / "styles.css").read_text(encoding="utf-8")
        rule = re.search(rf"\.{re.escape(name)}\s*\{{([^}}]*)\}}", css)
        assert rule, f".{name} has no rule in styles.css, so applyMode hides nothing"
        assert re.search(r"display:\s*none\s*!important", rule.group(1)), \
            "without !important an id selector's display (the toolbar's) wins over it"

    def test_nothing_takes_it_off(self):
        """Only adding and asking. A remove or toggle anywhere, or a second
        spelling of the name, is a path by which a re-render undoes the mode."""
        js = _js()
        uses = re.findall(r"[^\n]{0,40}\bMODE_OFF\b[^\n]{0,2}", js)
        allowed = re.compile(r"const MODE_OFF =|classList\.(add|contains)\(MODE_OFF\)")
        stray = [u.strip() for u in uses if not allowed.search(u)]
        assert not stray, f"MODE_OFF used other than add/contains: {stray}"
        assert js.count('"mode-off"') == 1, "spell the class through MODE_OFF only"


class TestThePageHasWhatTheServerNames:
    def test_every_control_the_server_can_hide_is_on_the_page(self):
        """A renamed id hides nothing and raises nothing: the control just stays,
        and answers a click with a 403. The one copy of this check: the other
        half of the table, that every request it names is a registered route,
        is tests/test_app_server.py's TestGateTables."""
        missing = set(server._CONTROL_ROUTES) - _page_ids()
        assert not missing, f"/api/capabilities can hide ids index.html lacks: {sorted(missing)}"

    def test_every_companion_goes_with_a_control_the_server_names(self):
        pairs = re.findall(r'"([\w-]+)":\s*\[([^\]]*)\]', _js_const("MODE_COMPANIONS"))
        assert pairs, "MODE_COMPANIONS did not parse"
        for control, panels in pairs:
            assert control in server._CONTROL_ROUTES, f"{control} is never in mode.hide"
            for panel in re.findall(r'"([^"]+)"', panels):
                assert panel in _page_ids(), f"companion {panel} is not on the page"

    def test_every_element_app_js_looks_up_exists(self):
        """Most lookups run at load, so one missing element throws there and
        every handler wired after it — Add Job's included — never attaches."""
        js = _js()
        looked_up = set(re.findall(r'getElementById\("([^"]+)"\)', js))
        made_here = set(re.findall(r'\bid="([^"$]+)"', js)) | set(re.findall(r'\.id\s*=\s*"([^"]+)"', js))
        missing = looked_up - _page_ids() - made_here
        assert not missing, f"app.js looks up ids nothing provides: {sorted(missing)}"


def test_the_add_job_form_sends_only_fields_the_server_reads():
    """The request model ignores a key it does not declare, so a field renamed
    on either side is dropped without an error — and the pasted description is
    what a server that cannot open links evaluates from."""
    js = _js()
    call = js[js.index('fetch("/api/jobs/add-async"'):]
    sent = re.search(r"JSON\.stringify\(\{([^}]*)\}\)", call).group(1)
    keys = {k.split(":")[0].strip() for k in sent.split(",") if k.strip()}
    assert "jd_text" in keys
    unread = keys - set(server.AddJobRequest.model_fields)
    assert not unread, f"the page sends fields AddJobRequest does not declare: {sorted(unread)}"


def test_the_progress_line_follows_what_was_sent():
    """A server given a description evaluates it and fetches nothing, whether or
    not it can open links, so "fetching description" is said only when the
    person sent none — not keyed on the paste-only flag, which is set only on a
    server that cannot open links."""
    js = _js()
    m = re.search(r'showEvalStatus\((\w+)\s*\?\s*"Evaluating job from the description you pasted', js)
    assert m, "the pasted-description progress line is gone, or no longer a ternary"
    assert m.group(1) == "jd_text", f"the progress line is keyed on {m.group(1)}, not on what was sent"


def test_the_evaluation_line_is_outside_the_panes_a_view_hides():
    """Add Job's outcome — the pending dot, a merge that did not finish, an
    error — goes only to #eval-status. Inside the table pane, which the Board
    view hides, a person who submitted from the Board saw none of it."""
    page = _page()
    chain = page.ancestors["eval-status"]
    assert "header" in {tag for tag, _ in chain}, "the evaluation line left the header"
    inside = {i for _, i in chain} & {"table-pane", "board-pane", "report-pane"}
    assert not inside, f"#eval-status sits inside {sorted(inside)}, which a view can hide"


def test_the_run_local_log_is_named_only_where_it_can_be_shown():
    """A hosted board puts the run-local panel away with its button, while an
    admin's run still reaches a viewer's page through the boot resume-poll: a
    failure message there must not send them to a log they cannot open."""
    js = _js()
    lines = [ln for ln in js.splitlines() if "see the log below the toolbar" in ln]
    assert lines, "the run-local failure messages no longer mention the log"
    for ln in lines:
        assert "localLogShown()" in ln, f"names the log unconditionally: {ln.strip()}"
    assert "localRun.panel.classList.contains(MODE_OFF)" in _js_function("localLogShown", js)
    pairs = dict(re.findall(r'"([\w-]+)":\s*\[([^\]]*)\]', _js_const("MODE_COMPANIONS")))
    assert '"local-run-panel"' in pairs.get("run-local-btn", ""), \
        "the panel no longer goes with Run local, so localLogShown answers the wrong question"


# ── the phone rule for the Add Job fields ───────────────────────────────────

def _css() -> str:
    return re.sub(r"/\*.*?\*/", "", (STATIC / "styles.css").read_text(encoding="utf-8"), flags=re.S)


def _css_blocks(css: str) -> list[tuple[str, str, int]]:
    """(prelude, body, offset) for each top-level block; an @-rule's body is
    its inner CSS, to be parsed again."""
    out, i = [], 0
    while (j := css.find("{", i)) >= 0:
        depth, k = 1, j + 1
        while depth:
            depth += {"{": 1, "}": -1}.get(css[k], 0)
            k += 1
        out.append((css[i:j].strip(), css[j + 1:k - 1], j))
        i = k
    return out


def _specificity(selector: str) -> tuple[int, int, int]:
    s = selector.strip()
    attrs = len(re.findall(r"\[[^\]]*\]", s))
    s = re.sub(r"\[[^\]]*\]", "", s)
    pseudo_elements = len(re.findall(r"::[\w-]+", s))
    s = re.sub(r"::[\w-]+", "", s)
    pseudo_classes = len(re.findall(r":[\w-]+", s))
    s = re.sub(r":[\w-]+(\([^)]*\))?", "", s)
    ids = len(re.findall(r"#[\w-]+", s))
    s = re.sub(r"#[\w-]+", "", s)
    classes = len(re.findall(r"\.[\w-]+", s))
    s = re.sub(r"\.[\w-]+", "", s)
    types = len(re.findall(r"(?<![\w-])[a-zA-Z][\w-]*", s))
    return ids, classes + attrs + pseudo_classes, types + pseudo_elements


def _font_px(body: str) -> float | None:
    m = re.search(r"font-size:\s*(\d+(?:\.\d+)?)px", body)
    return float(m.group(1)) if m else None


_FIELD = re.compile(r"#add-job-form\s+(input|textarea|select)\b")
_COARSE = re.compile(r"\(\s*pointer:\s*coarse\s*\)")


def _is_phone_query(prelude: str) -> bool:
    """An @media whose query list has `(pointer: coarse)` as a member of its
    own — an OR, so no width condition beside it can narrow it. Safari zooms a
    focused field under 16px whatever the viewport is, and a phone held in
    landscape is wider than any phone breakpoint."""
    if not prelude.startswith("@media"):
        return False
    return any(_COARSE.fullmatch(q.strip()) for q in prelude[len("@media"):].split(","))


def test_the_phone_query_is_not_a_width_gate():
    assert _is_phone_query("@media (pointer: coarse), (max-width: 600px)")
    assert _is_phone_query("@media (pointer:coarse)")
    # a landscape iPhone is 667-932 CSS px wide: a width gate misses it
    assert not _is_phone_query("@media (max-width: 600px)")
    assert not _is_phone_query("@media (pointer: coarse) and (max-width: 600px)")
    assert not _is_phone_query("@supports (pointer: coarse)")


def test_specificity_reads_the_selectors_it_is_used_on():
    assert _specificity('#add-job-form input[type="url"]') == (1, 1, 1)
    assert _specificity("#add-job-form input") == (1, 0, 1)
    assert _specificity("#add-job-form textarea:focus") == (1, 1, 1)


def test_the_phone_rule_reaches_every_add_job_field():
    """iOS Safari zooms into a focused field under 16px and does not zoom back.
    A media query adds no specificity, so the phone rule wins only where its
    selector matches the 13px rule's weight and comes later — a plain
    `#add-job-form input` (1,0,1) lost to `input[type="url"]` (1,1,1), and the
    URL field, the one the modal focuses, stayed at 13px on every phone. And
    the rule must reach a phone in landscape too, so it is found only under a
    `(pointer: coarse)` query (`_is_phone_query`), never a width gate alone."""
    blocks = _css_blocks(_css())
    small = [(sel.strip(), at) for prelude, body, at in blocks
             if not prelude.startswith("@") and (_font_px(body) or 16) < 16
             for sel in prelude.split(",") if _FIELD.search(sel)]
    assert small, "no Add Job field rule sets a font-size under 16px — the parse is stale"
    phone = [(sel.strip(), at) for prelude, body, at in blocks if _is_phone_query(prelude)
             for inner, inner_body, _ in _css_blocks(body)
             if (_font_px(inner_body) or 0) >= 16
             for sel in inner.split(",")]
    assert phone, ("styles.css has no 16px Add Job rule under a (pointer: coarse) query — "
                   "a width gate alone misses a phone in landscape")

    def norm(sel: str) -> str:
        return re.sub(r"\s+", " ", sel).strip()

    for base, base_at in small:
        target = norm(re.split(r"[\s>+~]+", base)[-1])  # the compound naming the field
        wins = [p for p, at in phone if norm(p).endswith(target)
                and (_specificity(p) > _specificity(base)
                     or (_specificity(p) == _specificity(base) and at > base_at))]
        assert wins, (f"{base} {_specificity(base)} keeps its small font on a phone: no later "
                      f"phone selector matching {target} weighs as much")


# ── Add-Job readiness, run under node ───────────────────────────────────────

NODE = shutil.which("node")
_READINESS_FUNCTIONS = ("addJobFeature", "setupCanFix", "appendSetupLink", "setAddJobStatus",
                        "applyAddJobFeature", "refreshAddJobFeature", "openAddJobModal")
_READINESS_DECLS = re.compile(r"^(?:const|let) (?:MODE_OFF|addJob\w*|ADD_JOB_JD_\w+)\b")

_STUB_DOM = """
const __hidden = %(hidden)s;
function __el(id) {
  const classes = new Set();
  return {
    id, hidden: Boolean(__hidden[id]), disabled: false, required: false,
    textContent: "", className: "", value: "", style: {}, children: [],
    classList: { add: (c) => classes.add(c), contains: (c) => classes.has(c) },
    appendChild(c) { this.children.push(c); }, focus() {}, reset() {},
  };
}
const __els = {};
const document = {
  getElementById: (id) => (__els[id] ||= __el(id)),
  createElement: () => __el(null),
};
let __answer = null;  // what /api/capabilities says next; null is a 500
async function fetch(url) {
  if (url !== "/api/capabilities") throw new Error("unexpected fetch " + url);
  const body = __answer;
  return { ok: body !== null, status: body === null ? 500 : 200, json: async () => body };
}
let CAPS = {};
const __settle = () => new Promise((r) => setTimeout(r, 0));
function __state() {
  const s = __els["add-job-status"], j = __els["add-job-jd"];
  return {
    submit_disabled: __els["add-job-submit"].disabled,
    status_hidden: s.hidden, status_class: s.className, status_text: s.textContent,
    jd_hidden: j.hidden, label_hidden: __els["add-job-jd-label"].hidden,
    jd_required: j.required, mark_hidden: __els["add-job-jd-required"].hidden,
  };
}
"""


def _readiness(scenario: str) -> list[dict]:
    """Run app.js's Add-Job readiness code — its own declarations and functions,
    not a copy — then `scenario`, which pushes __state() snapshots to __out."""
    if not NODE:
        pytest.skip("node is not installed")
    js = _js()
    page = _page()
    hidden = {i: "hidden" in a for i, a in page.attrs.items()}
    decls = "\n".join(ln for ln in js.splitlines() if _READINESS_DECLS.match(ln))
    funcs = "\n".join(_js_function(n, js) for n in _READINESS_FUNCTIONS)
    program = (_STUB_DOM % {"hidden": json.dumps(hidden)} + decls + "\n" + funcs
               + "\nconst __out = [];\n(async () => {\n" + scenario
               + "\nconsole.log(JSON.stringify(__out));\n})().catch((e) => { console.error(e); process.exit(1); });\n")
    # On stdin and as UTF-8 both ways: app.js carries non-ASCII text, which an
    # argv or the locale's code page would mangle on Windows.
    proc = subprocess.run([NODE, "-"], input=program, capture_output=True,
                          text=True, encoding="utf-8", timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


_BLOCKED = '{features: {add_job: {available: false, who: "user", message: "No LLM provider configured."}}}'
_READY = "{features: {add_job: {available: true, paste_only: false}}}"


class TestAddJobReadiness:
    def test_a_gap_closed_since_the_page_loaded_re_enables_evaluate(self):
        """The readiness at page load was a snapshot: after the key was saved
        (⚙ Setup in this tab, then Back; or whoever runs a hosted board), every
        re-open still said "not set up" with Evaluate disabled until a reload
        nothing asked for. Opening the form asks the server again."""
        before, after = _readiness(f"""
          CAPS = {_BLOCKED};
          __answer = {_READY};
          openAddJobModal();
          __out.push(__state());
          await __settle(); await __settle();
          __out.push(__state());
        """)
        assert before["submit_disabled"] and "warn" in before["status_class"]
        assert before["status_text"] == "No LLM provider configured."
        assert not after["submit_disabled"], "Evaluate stayed disabled after the server said ready"
        assert after["status_hidden"], "the stale 'not set up' sentence stayed on screen"

    def test_a_failed_ask_keeps_the_answer_shown(self):
        (after,) = _readiness(f"""
          CAPS = {_BLOCKED};
          __answer = null;
          openAddJobModal();
          await __settle(); await __settle();
          __out.push(__state());
        """)
        assert after["submit_disabled"] and not after["status_hidden"]

    def test_a_gap_that_opens_while_the_form_is_open_disables_evaluate(self):
        (after,) = _readiness(f"""
          CAPS = {_READY};
          __answer = {_BLOCKED};
          openAddJobModal();
          await __settle(); await __settle();
          __out.push(__state());
        """)
        assert after["submit_disabled"] and "warn" in after["status_class"]

    def test_a_server_that_reads_no_description_is_not_offered_the_box(self):
        """A server too old to send `features` is one whose request model drops
        `jd_text` unread and evaluates whatever the link gives — and that
        combination happens: a page reloaded after ⬆ Update, before the restart."""
        (old,) = _readiness("""
          CAPS = {};
          __answer = {};
          openAddJobModal();
          await __settle(); await __settle();
          __out.push(__state());
        """)
        assert old["jd_hidden"] and old["label_hidden"] and not old["jd_required"]

    def test_the_box_starts_hidden_until_the_server_says_it_reads_it(self):
        attrs = _page().attrs
        assert "hidden" in attrs["add-job-jd"] and "hidden" in attrs["add-job-jd-label"], \
            "index.html shows the description box before capabilities say it is read"

    def test_a_server_that_reads_it_shows_the_box_and_requires_it_when_paste_only(self):
        optional, paste_only = _readiness("""
          __answer = null;
          CAPS = {features: {add_job: {available: true, paste_only: false}}};
          openAddJobModal();
          __out.push(__state());
          CAPS = {features: {add_job: {available: true, paste_only: true}}};
          openAddJobModal();
          __out.push(__state());
        """)
        assert not optional["jd_hidden"] and not optional["label_hidden"]
        assert not optional["jd_required"] and optional["mark_hidden"]
        assert paste_only["jd_required"] and not paste_only["mark_hidden"]

    def test_a_page_restored_from_the_cache_asks_again(self):
        """Back from ⚙ Setup restores this page with the modal still open, so
        opening it again is not what re-asks: the pageshow handler is."""
        js = _js()
        m = re.search(r'addEventListener\("pageshow",[^\n]*\n([^\n]*)', js)
        assert m and "refreshAddJobFeature()" in m.group(0), \
            "no pageshow handler re-asks the server for Add-Job's readiness"
