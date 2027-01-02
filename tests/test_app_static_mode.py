"""The page's half of a hosted board's mode: what /api/capabilities says to hide
must reach the element meant, stay hidden whatever else the page re-renders, and
the Add-Job form must send what the server reads. The Setup wizard
(onboard.html/onboard.js) reads the same `mode`: a board's owner gets it without
what is the server's own. Most of these read the pages, the scripts and
styles.css as text — each guard holds a name that two files must agree on and
nothing else checks. The rules that are behaviour, not names (Add-Job's
readiness and its poll, the wizard's navigation, Danger zone and Save), run the
scripts' own functions under node against a stub DOM, and skip where node is
absent."""

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from pipeline.app import self_update, server  # noqa: E402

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


@pytest.mark.parametrize("page", ["index.html", "onboard.html"])
def test_both_pages_offer_the_source(page):
    """The AGPL's section 13: a hosted copy's users are offered its source."""
    text = (STATIC / page).read_text(encoding="utf-8")
    link = re.search(r'<h1>[^<]*<a class="source-link" href="([^"]+)"', text)
    assert link and link.group(1) == f"https://github.com/{self_update.TEMPLATE_REPO}"
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in (STATIC.parents[2] / "LICENSE").read_text(encoding="utf-8")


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
        assert "localPanelShown()" in ln, f"names the log unconditionally: {ln.strip()}"
    assert "localRun.panel.classList.contains(MODE_OFF)" in _js_function("localPanelShown", js)
    pairs = dict(re.findall(r'"([\w-]+)":\s*\[([^\]]*)\]', _js_const("MODE_COMPANIONS")))
    assert '"local-run-panel"' in pairs.get("run-local-btn", ""), \
        "the panel no longer goes with Run local, so localPanelShown answers the wrong question"


class TestTheLocalSearchConfigIsAskedForWhereItShows:
    """Its read is the machine's own on a hosted board (_LOCAL_ONLY_READS), and
    asked unconditionally at load it put a 403 in every owner's and viewer's
    console. The editor sits in the run-local panel, so it is asked for once
    capabilities have landed, and only where that panel can be shown."""

    def test_the_editor_sits_in_the_run_local_panel(self):
        chain = {i for _, i in _page().ancestors["local-search-status"]}
        assert "local-run-panel" in chain

    def test_the_boot_asks_after_capabilities_and_through_the_gate(self):
        js = _js()
        assert not re.search(r"^loadLocalSearch\(", js, re.M), "asked before capabilities"
        assert "capsLoaded.finally(loadLocalSearchIfShown);" in js

    def test_a_put_away_panel_asks_nothing(self):
        js = _js()
        stub = """
          const MODE_OFF = "mode-off";
          let __off = false;
          const localRun = {panel: {classList: {contains: (c) => __off && c === MODE_OFF}}};
          const localSearch = {status: {}, clear: {}, text: {}};
          function renderLocalSearchStatus() {}
          const __calls = [];
          async function fetch(url) {
            __calls.push(url);
            return {ok: true, json: async () => ({active: false, content: ""})};
          }
        """
        funcs = "\n".join(_js_function(n, js) for n in ("localPanelShown", "loadLocalSearch",
                                                         "loadLocalSearchIfShown"))
        hosted, local = _run_node(stub + funcs, """
          __off = true;
          loadLocalSearchIfShown();
          await new Promise((r) => setTimeout(r, 0));
          __out.push(__calls.slice());
          __off = false;
          loadLocalSearchIfShown();
          await new Promise((r) => setTimeout(r, 0));
          __out.push(__calls.slice());
        """)
        assert hosted == [] and local == ["/api/local-search"]

    def test_whoever_may_open_the_panel_may_make_the_read(self):
        """The panel shows wherever Run local does, so a caller allowed Run
        local and refused the read would still see a 403 in the console."""
        assert "/api/local-search" in server._LOCAL_ONLY_READS
        assert "/api/run-local" not in server._LAN_MUTABLE
        if ("POST", "/api/run-local") in server._OWNER_MUTABLE:
            assert "/api/local-search" in server._OWNER_READS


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
_READINESS_FUNCTIONS = ("addJobFeature", "setupCanFix", "refusedGap", "appendSetupLink",
                        "setAddJobStatus", "applyAddJobFeature", "askFeatures",
                        "refreshAddJobFeature", "openAddJobModal")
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
    setup_links: s.children.length,
  };
}
"""


def _run_node(program: str, scenario: str) -> list:
    """Run `program` (stubs, then a script's own code), then `scenario` in an
    async body that pushes what it observed to __out, and return __out."""
    if not NODE:
        pytest.skip("node is not installed")
    program += ("\nconst __out = [];\n(async () => {\n" + scenario
                + "\nconsole.log(JSON.stringify(__out));\n})()"
                + ".catch((e) => { console.error(e); process.exit(1); });\n")
    # On stdin and as UTF-8 both ways: the scripts carry non-ASCII text, which
    # an argv or the locale's code page would mangle on Windows.
    proc = subprocess.run([NODE, "-"], input=program, capture_output=True,
                          text=True, encoding="utf-8", timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _declarations(js: str, names) -> str:
    """The one-line top-level `const`/`let`/`class` declarations of `names`,
    each found, so a renamed one fails here rather than as a ReferenceError."""
    pattern = re.compile(rf"^(?:const|let|class) ({'|'.join(map(re.escape, names))})\b")
    lines = [ln for ln in js.splitlines() if pattern.match(ln)]
    missing = set(names) - {pattern.match(ln).group(1) for ln in lines}
    assert not missing, f"no one-line top-level declaration of {sorted(missing)}"
    return "\n".join(lines)


def _readiness(scenario: str) -> list[dict]:
    """Run app.js's Add-Job readiness code — its own declarations and functions,
    not a copy — then `scenario`, which pushes __state() snapshots to __out."""
    js = _js()
    page = _page()
    hidden = {i: "hidden" in a for i, a in page.attrs.items()}
    decls = "\n".join(ln for ln in js.splitlines() if _READINESS_DECLS.match(ln))
    funcs = "\n".join(_js_function(n, js) for n in _READINESS_FUNCTIONS)
    return _run_node(_STUB_DOM % {"hidden": json.dumps(hidden)} + decls + "\n" + funcs, scenario)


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

    def test_a_hosted_gap_the_person_closes_in_setup_offers_setup(self):
        """On a board the person's own AI key and profile are theirs to add in
        ⚙ Setup (who: "you"), and the owner's page shows Setup, so Evaluate's
        reason comes with the link. A gap only the server's admin can fix does
        not, and nor does any gap where the page hides Setup (a LAN viewer)."""
        yours, theirs, hidden = _readiness("""
          __answer = null;
          CAPS = {features: {add_job: {available: false, who: "you",
                  message: "This board has no AI key yet."}}};
          openAddJobModal();
          __out.push(__state());
          __els["add-job-status"].children.length = 0;
          CAPS = {features: {add_job: {available: false, who: "admin",
                  message: "This server can't evaluate jobs yet."}}};
          openAddJobModal();
          __out.push(__state());
          __els["add-job-status"].children.length = 0;
          document.getElementById("setup-link").classList.add(MODE_OFF);
          CAPS = {features: {add_job: {available: false, who: "you", message: "x"}}};
          openAddJobModal();
          __out.push(__state());
        """)
        assert yours["setup_links"] == 1 and yours["status_text"] == "This board has no AI key yet."
        assert theirs["setup_links"] == 0
        assert hidden["setup_links"] == 0

    def test_a_refusal_finds_its_gap_by_its_sentence(self):
        """The route answers a readiness refusal with the gap's own message, so
        the profile's 409 gets Setup's link as a key's 503 does, and a refusal
        that is no gap (the work slot's) gets none."""
        (found,) = _readiness("""
          const f = {who: "admin", missing: [
            {code: "candidate_profile", who: "you", message: "Your profile isn't on this board yet."},
            {code: "node", who: "admin", message: "Ask whoever runs this server."}]};
          __out.push({
            profile: setupCanFix(refusedGap(f, "Your profile isn't on this board yet.")),
            node: setupCanFix(refusedGap(f, "Ask whoever runs this server.")),
            busy: refusedGap(f, "Your Setup save is still running — try again when it finishes."),
            bare: refusedGap({missing: ["provider_key"]}, "provider_key"),
          });
        """)
        assert found == {"profile": True, "node": False, "busy": None, "bare": None}


# ── Add-Job's poll, run under node ───────────────────────────────────────────

_POLL_STUB = """
const __timers = [];
function setTimeout(fn) { __timers.push(fn); }
const __kids = [];
const evalStatus = {
  className: "", hidden: true,
  set innerHTML(v) { __kids.length = 0; },
  appendChild(c) { __kids.push(c); },
};
const document = { createElement: () => ({ className: "", textContent: "" }) };
let CAPS = {};
let __answer = () => { throw new TypeError("Failed to fetch"); };
let __asked = 0;
async function fetch(url) { __asked += 1; return __answer(); }
async function finishAddJob() {}
async function __drain(n) { for (let k = 0; k < n && __timers.length; k++) await __timers.shift()(); }
const __said = () => ({ text: __kids.map((k) => k.textContent).join(""), cls: evalStatus.className,
                        polling: __timers.length > 0, asked: __asked });
"""


def _poll(scenario: str) -> list[dict]:
    js = _js()
    decls = _declarations(js, ("ADD_JOB_POLL_MS", "ADD_JOB_WATCH_MS", "ADD_JOB_POLL_MISSES",
                               "SIGNED_OUT"))
    funcs = "\n".join(_js_function(n, js) for n in ("pollAddJobStatus", "showEvalStatus",
                                                     "hostedMode"))
    return _run_node(_POLL_STUB + decls + "\n" + funcs, scenario)


class TestAddJobPollLosesContact:
    """Behind the sign-in proxy an expired session's poll never gets an answer,
    and the page used to watch it for fifteen minutes before saying anything."""

    def test_polls_that_get_no_answer_stop_and_say_why(self):
        hosted, local = _poll("""
          CAPS = {mode: {kind: "owner"}};
          pollAddJobStatus("j1");
          await __drain(10);
          __out.push(__said());
          CAPS = {};
          __asked = 0;
          pollAddJobStatus("j2");
          await __drain(10);
          __out.push(__said());
        """)
        assert hosted["text"].startswith("You may have been signed out — reload this page.")
        assert not hosted["polling"] and hosted["asked"] == 4
        assert local["text"].startswith("Lost contact with the server")
        assert not local["polling"]

    def test_a_redirect_is_the_sign_in_page_and_stops_at_once(self):
        (said,) = _poll("""
          __answer = () => ({ok: true, status: 200, redirected: true,
                             json: async () => { throw new SyntaxError("html"); }});
          pollAddJobStatus("j1");
          await __drain(10);
          __out.push(__said());
        """)
        assert said["asked"] == 1 and not said["polling"]
        assert said["text"].startswith("You may have been signed out")

    def test_a_gateway_answer_while_the_board_restarts_keeps_watching(self):
        (said,) = _poll("""
          __answer = () => ({ok: false, status: 502, redirected: false, json: async () => ({})});
          pollAddJobStatus("j1");
          await __drain(10);
          __out.push(__said());
        """)
        assert said["polling"] and said["asked"] == 10 and said["text"] == ""


# ── the Setup wizard (onboard.html / onboard.js) ────────────────────────────

def _onboard_js() -> str:
    return (STATIC / "onboard.js").read_text(encoding="utf-8")


def _onboard_html() -> str:
    return (STATIC / "onboard.html").read_text(encoding="utf-8")


class _Tags(HTMLParser):
    """Every start tag in a page: (tag, attrs, the attrs of each open ancestor)."""

    def __init__(self):
        super().__init__()
        self.stack: list[tuple[str, dict]] = []
        self.tags: list[tuple[str, dict, list[dict]]] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.tags.append((tag, a, [x for _, x in self.stack]))
        if tag not in _Elements.VOID:
            self.stack.append((tag, a))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return


def _wizard_tags() -> _Tags:
    parser = _Tags()
    parser.feed(_onboard_html())
    return parser


def _wizard_ids() -> set[str]:
    return {a["id"] for _, a, _ in _wizard_tags().tags if a.get("id")}


def _wizard_steps() -> list[dict]:
    """Each step section's data attributes, in page order, as `dataset` has them."""
    return [{"name": a.get("data-name"), "title": a.get("data-title"),
             **({"localOnly": ""} if "data-local-only" in a else {})}
            for tag, a, _ in _wizard_tags().tags
            if tag == "section" and "step" in (a.get("class") or "").split()]


def _local_only(element_id: str) -> bool:
    """Whether the element, or anything around it, is marked data-local-only."""
    for _, attrs, ancestors in _wizard_tags().tags:
        if attrs.get("id") == element_id:
            return any("data-local-only" in a for a in [attrs, *ancestors])
    raise AssertionError(f"onboard.html has no #{element_id}")


class TestTheWizardPage:
    def test_it_hides_with_the_class_app_js_hides_with(self):
        """One class, which styles.css makes win over any display rule, and
        which onboard.html loads: a second spelling would hide nothing."""
        line = next(ln for ln in _onboard_js().splitlines() if ln.startswith("const MODE_OFF "))
        assert line == _js_const("MODE_OFF")
        assert 'href="styles.css"' in _onboard_html()

    def test_nothing_takes_it_off(self):
        """showStep and revealDangerZone set `hidden` on the same elements, so
        only a class nothing removes keeps a hosted board's hidden parts hidden."""
        js = _onboard_js()
        uses = re.findall(r"[^\n]{0,40}\bMODE_OFF\b[^\n]{0,2}", js)
        allowed = re.compile(r"const MODE_OFF =|classList\.(add|contains)\(MODE_OFF\)")
        stray = [u.strip() for u in uses if not allowed.search(u)]
        assert not stray, f"MODE_OFF used other than to add it: {stray}"
        assert js.count('"mode-off"') == 1, "spell the class through MODE_OFF only"
        assert "classList.remove" not in js and "classList.toggle(MODE_OFF" not in js

    def test_every_element_onboard_js_looks_up_exists(self):
        looked_up = set(re.findall(r'getElementById\("([^"]+)"\)', _onboard_js()))
        missing = looked_up - _wizard_ids()
        assert not missing, f"onboard.js looks up ids onboard.html lacks: {sorted(missing)}"

    def test_every_step_is_named_and_titled_once(self):
        """Steps are addressed by name, so a renamed step or a name onboard.js
        asks for that no step carries would land the wizard on step one."""
        steps = _wizard_steps()
        names = [s["name"] for s in steps]
        assert all(names) and all(s["title"] for s in steps), steps
        assert len(names) == len(set(names)), names
        asked = set(re.findall(r'stepNamed\("([^"]+)"\)', _onboard_js()))
        assert asked and asked <= set(names), sorted(asked - set(names))
        assert not re.search(r"current === \d|showStep\(\d|STEP_TITLES", _onboard_js()), \
            "a step addressed by its position again"

    def test_what_is_the_servers_own_is_marked_local_only(self):
        """A board's owner is refused the reset, the folder picker and the MCP
        registration, and every Local settings field (mode.refused_fields), so
        each is on no hosted page. The review is the last step on every page."""
        for element_id in ("danger-zone", "local-handoff-browse", "register-bridge-btn"):
            assert _local_only(element_id), element_id
        for cid, _ in server._OWNER_REFUSED_FIELDS.values():
            assert _local_only(cid), f"#{cid} (a refused field) is on the owner's page"
        steps = _wizard_steps()
        assert [s["name"] for s in steps if "localOnly" in s] == ["local"]
        assert "localOnly" not in steps[-1]

    def test_every_companion_names_a_control_on_the_page(self):
        named = {a["data-goes-with"] for _, a, _ in _wizard_tags().tags if "data-goes-with" in a}
        assert named and named <= _wizard_ids(), sorted(named - _wizard_ids())
        refused = {cid for cid, _ in server._OWNER_REFUSED_FIELDS.values()}
        assert named <= refused, f"data-goes-with names controls nothing refuses: {sorted(named - refused)}"

    def test_the_two_pages_say_signed_out_the_same_way(self):
        line = next(ln for ln in _onboard_js().splitlines() if ln.startswith("const SIGNED_OUT "))
        assert line == _js_const("SIGNED_OUT")

    def test_the_upload_caps_are_the_servers(self):
        """The page checks a file's size before sending it, because past the
        hosted proxy's limit the refusal is an HTML page, never a sentence;
        until load-config answers with the server's numbers, these are used."""
        from pipeline.app import onboard
        line = next(ln for ln in _onboard_js().splitlines() if ln.startswith("const uploadMaxBytes "))
        caps = {k: eval(v, {}) for k, v in re.findall(r"(\w+): ([\d *]+)", line)}  # noqa: S307
        assert caps == {"resume": onboard.RESUME_UPLOAD_MAX_BYTES,
                        "guidance": onboard.GUIDANCE_IMPORT_MAX_BYTES}

    def test_the_resume_is_sent_as_the_body_parse_resume_reads(self):
        """parse-resume takes the file itself with its name in ?filename=, so it
        can be refused at the cap as it arrives; FormData would be a 400."""
        js = _onboard_js()
        call = js[js.index("/api/onboard/parse-resume"):][:200]
        assert "?filename=${encodeURIComponent(file.name)}" in call and "body: file" in call
        params = server.app.url_path_for  # the route exists under that path
        assert params("onboard_parse_resume") == "/api/onboard/parse-resume"

    def test_the_replace_button_is_the_one_the_refusal_names(self):
        """The cloud-overwrite refusal tells the person which button goes ahead,
        and that button resends with the flag the server reads."""
        sentence = server._cloud_setup_sentence([{"secret": "CV_MD_B64", "what": "your CV"}],
                                                owner=True)
        label = re.search(r"“([^”]+)”", sentence).group(1)
        button = re.search(r'<button[^>]*id="replace-cloud-btn"[^>]*>([^<]+)</button>',
                           _onboard_html())
        assert button and button.group(1) == label
        assert "f.replace_cloud_setup = true" in _onboard_js()


# ── the wizard's behaviour, run under node ───────────────────────────────────

_WIZARD_DOM = """
function __el(id, extra) {
  const classes = new Set();
  return Object.assign({
    id, hidden: true, disabled: false, textContent: "", className: "", dataset: {},
    children: [], files: [], value: "",
    classList: { add: (c) => classes.add(c), contains: (c) => classes.has(c),
                 toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)) },
    closest: () => null, appendChild(c) { this.children.push(c); },
  }, extra || {});
}
const __labels = {};
const __els = {};
const steps = %(steps)s.map((d) => __el(null, { dataset: d }));
const document = {
  getElementById: (id) => (__els[id] ||= __el(id, {
    closest: () => (__labels[id] ||= __el("label of " + id)),
  })),
  createElement: () => __el(null),
  querySelectorAll: (sel) => {
    if (sel === "[data-local-only]") {
      return [...steps.filter((s) => "localOnly" in s.dataset), document.getElementById("danger-zone")];
    }
    if (sel === "[data-hosted]" || sel.startsWith("[data-goes-with=")) return [];
    throw new Error("unexpected selector " + sel);
  },
};
const stepper = { children: [], set innerHTML(v) { this.children = []; },
                  appendChild(c) { this.children.push(c); } };
const backBtn = __el("back-btn"), nextBtn = __el("next-btn");
const submitBtn = __el("submit-btn"), cancelBtn = __el("cancel-btn");
const replaceCloudBtn = __el("replace-cloud-btn");
let current = 0;
function renderReview() {}
function loadLocalProviders() {}
const __hidden = (id) => document.getElementById(id).classList.contains(MODE_OFF);
const __walk = () => {
  showStep(stepNamed("resume"));
  const seen = [current];
  for (let n = stepAfter(current, 1); n !== current; n = stepAfter(current, 1)) {
    showStep(n);
    seen.push(current);
  }
  return seen.map((i) => steps[i].dataset.name);
};
"""


def _wizard(scenario: str, more: tuple[str, ...] = ()) -> list:
    js = _onboard_js()
    decls = _declarations(js, ("MODE_OFF", "pageMode", "ownerPage", "hostedPage", "skippedSteps"))
    funcs = "\n".join(_js_function(n, js) for n in (
        "stepNamed", "stepAfter", "renderStepper", "showStep", "hideControl", "applyPageMode",
        *more))
    return _run_node(_WIZARD_DOM % {"steps": json.dumps(_wizard_steps())} + decls + "\n" + funcs,
                     scenario)


class TestTheWizardSkipsWhatIsTheServers:
    """Steps used to be addressed by position (`current === 5`), so hiding one
    meant renumbering every check. A board's owner skips the Local settings
    step: it is not in the stepper, and nothing — Next, Back, or a jump to it —
    lands on it."""

    NAMES = [s["name"] for s in _wizard_steps()]

    def test_a_local_page_walks_every_step(self):
        (seen,) = _wizard("""
          renderStepper();
          __out.push({walk: __walk(), stepper: stepper.children.map((li) => li.textContent)});
        """)
        assert seen["walk"] == self.NAMES
        assert seen["stepper"] == [f"{i + 1}. {s['title']}" for i, s in enumerate(_wizard_steps())]

    def test_the_owner_never_lands_on_the_local_step(self):
        (seen,) = _wizard("""
          pageMode = {kind: "owner", refused_fields: {batch_cli: "local-cli-select"}};
          renderStepper();
          showStep(stepNamed("provider"));
          applyPageMode();
          const fromProvider = steps[stepAfter(current, 1)].dataset.name;
          showStep(stepNamed("review"));
          const back = steps[stepAfter(current, -1)].dataset.name;
          showStep(stepNamed("local"));
          const jumped = steps[current].dataset.name;
          __out.push({
            walk: __walk(), stepper: stepper.children.map((li) => li.textContent),
            fromProvider, back, jumped, submit: !submitBtn.hidden, next: !nextBtn.hidden,
            danger: __hidden("danger-zone"), cli: __labels["local-cli-select"].classList.contains(MODE_OFF),
          });
        """)
        shown = [n for n in self.NAMES if n != "local"]
        assert seen["walk"] == shown
        titles = [s["title"] for s in _wizard_steps() if s["name"] != "local"]
        assert seen["stepper"] == [f"{i + 1}. {t}" for i, t in enumerate(titles)]
        assert seen["fromProvider"] == "review" and seen["back"] == "provider"
        assert seen["jumped"] == "review", "a jump to a skipped step stayed on it"
        assert seen["submit"] and not seen["next"]
        assert seen["danger"] and seen["cli"]

    def test_a_viewer_is_shown_nothing_of_the_servers_either(self):
        (seen,) = _wizard("""
          pageMode = {kind: "lan", hide: []};
          applyPageMode();
          __out.push({danger: __hidden("danger-zone"), walk: __walk()});
        """)
        assert seen["danger"] and "local" not in seen["walk"]


class TestEnterSavesOnlyFromTheLastStep:
    """Enter in any field submits the form, and the hidden Save button is
    still its default button: Enter on the Provider step used to run the
    whole Save from there, skipping the step's own post of the key to the
    board's .env (the key the page says the board keeps) and Review with it.
    Before the last step Enter is Next; the replace-the-cloud go-ahead, a Save
    itself, goes whenever the person steps back."""

    STUBS = """
      const __posts = [];
      // Global, as the page's own are: goNext and onWizardSubmit call them.
      globalThis.validateStep = () => true;
      globalThis.saveProviderStep = async () => { __posts.push("/api/onboard/local-config"); return true; };
      globalThis.saveSetup = async () => { __posts.push("/api/onboard"); };
      let __pending = null;
      nextBtn.click = () => { __pending = goNext(); };
      const __enter = async () => {
        __pending = null;
        onWizardSubmit({ preventDefault() {} });
        await __pending;
        return { posts: __posts.splice(0), step: steps[current].dataset.name };
      };
      renderStepper();
    """

    def _run(self, scenario):
        return _wizard(self.STUBS + scenario, more=("goNext", "onWizardSubmit"))

    @pytest.mark.parametrize("kind", ["local", "owner"])
    def test_enter_on_the_provider_step_is_next(self, kind):
        (seen,) = self._run(f"""
          pageMode = {{kind: "{kind}", refused_fields: {{}}}};
          applyPageMode();
          showStep(stepNamed("provider"));
          __out.push(await __enter());
        """)
        assert seen["posts"] == ["/api/onboard/local-config"]
        names = [s["name"] for s in _wizard_steps()]
        after = names[names.index("provider") + 1:]
        expected = after[0] if kind == "local" else next(n for n in after if n != "local")
        assert seen["step"] == expected

    def test_enter_before_the_last_step_never_saves(self):
        (about, busy, last) = self._run("""
          showStep(stepNamed("about"));
          __out.push(await __enter());
          nextBtn.disabled = true;               // the Provider step's post is out
          showStep(stepNamed("provider"));
          __out.push(await __enter());
          nextBtn.disabled = false;
          showStep(stepNamed("review"));
          __out.push(await __enter());
        """)
        assert about["posts"] == [] and about["step"] != "about"
        assert busy == {"posts": [], "step": "provider"}
        assert last == {"posts": ["/api/onboard"], "step": "review"}

    def test_the_replace_go_ahead_goes_when_the_person_steps_back(self):
        (seen,) = self._run("""
          showStep(stepNamed("review"));
          replaceCloudBtn.hidden = false;        // a 409 asked for it
          const onReview = !replaceCloudBtn.hidden;
          showStep(stepNamed("provider"));
          const back = !replaceCloudBtn.hidden;
          showStep(stepNamed("review"));
          __out.push({onReview, back, again: !replaceCloudBtn.hidden});
        """)
        assert seen == {"onReview": True, "back": False, "again": False}


_SAVED_CONFIG_DOM = """
const __danger = { hidden: true, classList: { add() {} } };
const document = { getElementById: (id) => (id === "danger-zone" ? __danger : null) };
let __answer = null;
async function fetch() { return __answer(); }
let __editing = false;
function allowExistingResume() {}
function prefillForm() {}
function showSearchDetailWarning() {}
function enterEditMode() { __editing = true; }
function refreshApiKeyHint() {}
function showBanner() {}
const __json = (status, body) => () => ({ok: status < 400, status, redirected: false,
                                         json: async () => body});
"""


def _saved_config(scenario: str) -> list:
    js = _onboard_js()
    decls = _declarations(js, ("pageMode", "ownerPage", "hostedPage", "SIGNED_OUT",
                               "Unreachable", "uploadMaxBytes"))
    funcs = "\n".join(_js_function(n, js) for n in ("boardFetch", "revealDangerZone",
                                                     "loadSavedConfig"))
    return _run_node(_SAVED_CONFIG_DOM + decls + "\n" + funcs, scenario)


class TestTheDangerZoneNeedsAnAnswer:
    """The reset panel used to appear whenever load-config failed — on a hosted
    board, where the server refuses that read, a reset button the same server
    refuses too. It now needs the server to say there is something to wipe."""

    @pytest.mark.parametrize("answer", [
        "() => { throw new TypeError('Failed to fetch'); }",
        "__json(500, {detail: 'boom'})",
        "__json(403, {detail: 'That isn\\'t available on the hosted board.'})",
        "() => ({ok: true, status: 200, redirected: true, json: async () => { throw new Error(); }})",
        "__json(200, {has_state: false, configured: false})",
        "__json(200, {configured: false})",          # an answer that does not say
    ])
    def test_no_answer_or_nothing_to_wipe_reveals_nothing(self, answer):
        (seen,) = _saved_config(f"""
          __answer = {answer};
          await loadSavedConfig();
          __out.push({{hidden: __danger.hidden}});
        """)
        assert seen["hidden"]

    def test_results_to_wipe_reveal_it_and_the_caps_are_taken(self):
        (seen,) = _saved_config("""
          __answer = __json(200, {has_state: true, configured: true, form: {},
                                  upload_max_bytes: {resume: 1000, guidance: "x"}});
          await loadSavedConfig();
          __out.push({hidden: __danger.hidden, caps: uploadMaxBytes, editing: __editing});
        """)
        assert not seen["hidden"] and seen["editing"]
        assert seen["caps"]["resume"] == 1000
        assert seen["caps"]["guidance"] == 5 * 1024 * 1024, "a value that is no number was taken"


_SAVE_DOM = """
function __el(id) { return { id, hidden: true, disabled: false, textContent: "", files: [] }; }
const __els = {};
const document = { getElementById: (id) => (__els[id] ||= __el(id)) };
const submitBtn = __el("submit-btn"), nextBtn = __el("next-btn"), resumeInput = __el("resume");
let resumeOnFile = true;
let __said = { text: "", kind: "" };
function showAction(text, kind) { __said = { text, kind }; }
function collectForm() { return { name: "Pat", api_key: "" }; }
function apiKeyRequired() { return false; }
function readGeminiLimits() { return {}; }
function showStep() {}
function stepNamed() { return 0; }
let __statusReads = 0;
async function loadStatus() { __statusReads += 1; return true; }
function showCloudSetupNotHere() {}
const __sent = [];
let __answers = [];
let __reachable = true;     // whether the board answers anything after the Save
async function fetch(url, opts) {
  if (url === "/api/capabilities") {
    if (!__reachable) throw new TypeError("Failed to fetch");
    return {ok: true, status: 200, redirected: false, json: async () => ({})};
  }
  __sent.push(JSON.parse(opts.body.get("form")));
  return __answers.shift()();
}
const __json = (status, body) => () => ({ok: status < 400, status, redirected: false,
                                         json: async () => body});
const __state = () => ({ ...__said, replace: !replaceCloudBtn.hidden, statusReads: __statusReads,
                         sent: __sent });
"""

_CLOUD_409 = ("__json(409, {detail: \"Your copy already has your CV saved on GitHub, and this "
              "board doesn't have it. … Choose “Replace what's saved on GitHub” to go ahead.\", "
              "cloud_setup: [{secret: \"CV_MD_B64\", what: \"your CV\"}]})")
_SAVED = "__json(200, {ok: true, repo: \"pat/job-search\", secrets_written: [\"CV_MD_B64\"], warnings: []})"


def _save(scenario: str) -> list:
    js = _onboard_js()
    decls = _declarations(js, ("pageMode", "ownerPage", "hostedPage", "SIGNED_OUT",
                               "Unreachable", "uploadMaxBytes", "megabytes", "cloudSetupNotHere",
                               "replaceCloudBtn"))
    funcs = "\n".join(_js_function(n, js) for n in ("boardFetch", "boardAnswers",
                                                     "saveRefusal", "saveSetup"))
    return _run_node(_SAVE_DOM + decls + "\n" + funcs, scenario)


class TestTheSave:
    def test_a_save_that_would_replace_the_cloud_setup_asks_then_resends(self):
        """The server refuses a Save that would replace a setup the copy has on
        GitHub and this server lacks (409 with `cloud_setup`); the person's
        go-ahead is the button, and only that resend carries the flag."""
        refused, saved = _save(f"""
          pageMode = {{kind: "owner"}};
          __answers = [{_CLOUD_409}, {_SAVED}];
          await saveSetup(false);
          __out.push(__state());
          await saveSetup(true);
          __out.push(__state());
        """)
        assert refused["replace"] and "Replace what's saved on GitHub" in refused["text"]
        assert refused["kind"] == "error"
        assert "replace_cloud_setup" not in refused["sent"][0]
        assert saved["sent"][1]["replace_cloud_setup"] is True
        assert not saved["replace"] and saved["kind"] == "ok"

    def test_both_are_sent_to_the_boards_run_now(self):
        """▶ Run now is the owner's too, so the hosted success line says where
        the setup went, that the daily picks it up, and that the board's Run
        now searches today — the button that says what a run costs and what
        is in its way first. No secret names hosted."""
        owner, local = _save(f"""
          pageMode = {{kind: "owner"}};
          __answers = [{_SAVED}];
          await saveSetup(false);
          __out.push(__state());
          pageMode = {{kind: "local"}};
          __answers = [{_SAVED}];
          await saveSetup(false);
          __out.push(__state());
        """)
        assert "CV_MD_B64" not in owner["text"]
        assert "saved on this board and in pat/job-search" in owner["text"]
        assert 'go back to your board and click "Run now"' in owner["text"]
        assert "Run now" in local["text"]
        assert re.search(r'id="run-btn"[^>]*>▶ Run now<', (STATIC / "index.html").read_text(
            encoding="utf-8")), "the wizard names a button the board no longer has"

    THROWN = "() => { throw new TypeError('Failed to fetch'); }"

    @pytest.mark.parametrize("kind, answer, reachable, said", [
        ("owner", "__json(504, {})", True,
         "This may still be finishing — reload this page in a minute."),
        ("local", "__json(504, {})", True,
         "This may still be finishing — reload this page in a minute."),
        ("owner", THROWN, True, "This may still be finishing — reload this page in a minute."),
        ("owner", THROWN, False,
         "You may have been signed out — reload this page. Your changes may not have been "
         "saved — sign in again and check them."),
        ("local", THROWN, False,
         "Lost contact with the server while saving — check that it's still running, then reload "
         "this page."),
        ("owner", "() => ({ok: true, status: 200, redirected: true, json: async () => ({})})", True,
         "You may have been signed out — reload this page. Nothing was saved."),
    ])
    def test_no_answer_says_what_may_have_happened_and_reads_the_status_again(
            self, kind, answer, reachable, said):
        """The Save runs to its end whether or not anyone waits, so a gateway
        that gave up (nginx's 504 at 300 s) or a dropped answer may still be
        finishing; a redirect is the sign-in proxy's, and the board never saw
        it. Behind that proxy an expired session's redirect goes on to GitHub,
        which fetch cannot follow, so it throws like a dropped answer: a board
        that then answers nothing at all is read as a signed-out one."""
        (seen,) = _save(f"""
          pageMode = {{kind: "{kind}"}};
          __answers = [{answer}];
          __reachable = {json.dumps(reachable)};
          await saveSetup(false);
          __out.push(__state());
        """)
        assert seen["text"] == said and seen["kind"] == "error"
        assert seen["statusReads"] == 1 and not seen["replace"]

    def test_the_owner_is_told_what_is_being_saved_where(self):
        """The progress line, like the success line, says nothing of secrets
        to a hosted owner."""
        (seen,) = _save("""
          pageMode = {kind: "owner"};
          __answers = [() => { __out.push(__said.text); return __json(200, {ok: true})(); }];
          await saveSetup(false);
        """)
        assert seen == "Saving your setup on this board and on GitHub… this can take a few minutes."

    def test_a_proxy_refusal_of_the_upload_is_said_in_words(self):
        (seen,) = _save("""
          pageMode = {kind: "owner"};
          __answers = [__json(413, {})];
          await saveSetup(false);
          __out.push(__state());
        """)
        assert seen["text"] == "That résumé is over 5 MB — upload a smaller one."


_PROVIDER_STEP_DOM = """
const __fields = { provider: "gemini", batch_model: "", api_key: "" };
const form = { querySelector: (sel) => {
  const name = /name="(\\w+)"/.exec(sel)[1];
  return { get value() { return __fields[name]; } };
} };
const document = { getElementById: () => ({ hidden: true }) };
function apiKeyRequired() { return false; }
function readGeminiLimits() { return {}; }
function geminiFreeTierOn() { return true; }
let __said = null;
function showAction(text, kind) { __said = { text, kind }; }
let __answers = [];
let __posts = 0;
async function fetch() { __posts += 1; return __answers.shift()(); }
const __json = (status, body) => () => ({ok: status < 400, status, redirected: false,
                                         json: async () => body});
"""

_SKIPPED = ("__json(200, {ok: true, updated: [], kept: [], skipped: [\"BATCH_PROVIDER\", \"BATCH_MODEL\"], "
            "warning: \"This board has no Gemini key, so its AI provider wasn't changed. Type your "
            "Gemini key on this step to use Gemini on the board too.\"})")


def _provider_step(scenario: str) -> list:
    js = _onboard_js()
    decls = _declarations(js, ("pageMode", "ownerPage", "hostedPage", "SIGNED_OUT",
                               "Unreachable", "here", "providerSkipSaidFor"))
    funcs = "\n".join(_js_function(n, js) for n in ("boardFetch", "saveProviderStep"))
    return _run_node(_PROVIDER_STEP_DOM + decls + "\n" + funcs, scenario)


class TestLeavingTheProviderStep:
    """Leaving the step saves its answers on the server and says what the
    server answered. On a board with no key for the chosen provider, the
    answer asks for the key on this step, so the step stays — once."""

    def test_a_provider_the_board_cannot_take_stops_once(self):
        first, second = _provider_step(f"""
          pageMode = {{kind: "owner"}};
          __answers = [{_SKIPPED}, {_SKIPPED}];
          __out.push({{go: await saveProviderStep(), said: __said}});
          __out.push({{go: await saveProviderStep(), said: __said}});
        """)
        assert first["go"] is False and first["said"]["kind"] == "warn"
        assert "Type your Gemini key on this step" in first["said"]["text"]
        assert second["go"] is True, "Next again must go on"

    def test_a_refusal_stays_and_another_failure_is_said_and_passed(self):
        refused, broken, unreached = _provider_step("""
          __answers = [__json(400, {detail: "That key has a line break in it."}),
                       __json(500, {}),
                       () => { throw new TypeError("Failed to fetch"); }];
          __out.push({go: await saveProviderStep(), said: __said});
          __out.push({go: await saveProviderStep(), said: __said});
          pageMode = {kind: "owner"};
          __out.push({go: await saveProviderStep(), said: __said});
        """)
        assert refused == {"go": False, "said": {"text": "That key has a line break in it.",
                                                 "kind": "error"}}
        assert broken["go"] is True and broken["said"]["kind"] == "error"
        assert unreached["go"] is False
        assert unreached["said"]["text"] == "You may have been signed out — reload this page."

    def test_nothing_to_save_posts_nothing(self):
        (seen,) = _provider_step("""
          __fields.provider = "";
          __out.push({go: await saveProviderStep(), posts: __posts});
        """)
        assert seen == {"go": True, "posts": 0}


_LOCAL_STEP_DOM = """
const __byName = {}, __byId = {}, __sections = [];
function __make(tag, a) {
  const on = {}, classes = new Set();
  let options = (a.options || []).map(([value, textContent]) => ({value, textContent}));
  let picked = options[0];
  const el = {
    id: a.id, name: a.name, type: a.type, dataset: a.dataset || {}, hidden: false,
    disabled: false, checked: false, value: "", textContent: "", className: "", files: [],
    children: [],
    classList: { add: (c) => classes.add(c), contains: (c) => classes.has(c),
                 toggle: (c, yes) => (yes ? classes.add(c) : classes.delete(c)) },
    closest: () => null, removeAttribute() {}, focus() {},
    addEventListener: (type, fn) => (on[type] ||= []).push(fn),
    fire: (type) => Promise.all((on[type] || []).map((fn) => fn({ currentTarget: el }))),
    appendChild(c) {
      if (tag !== "select") return this.children.push(c);
      options.push(c);
      picked ||= c;
    },
    querySelector: (sel) => __byName[/name="([^"]+)"/.exec(sel)[1]] || null,
    querySelectorAll: () => [],
  };
  // A select holds one of its options' values or "", so setting it to anything
  // else reads back as "".
  if (tag === "select") Object.defineProperties(el, {
    value: { get: () => (picked ? picked.value : ""),
             set: (v) => { picked = options.find((o) => o.value === v); } },
    selectedOptions: { get: () => (picked ? [picked] : []) },
    innerHTML: { set: (html) => {
      options = html ? [{ value: "", textContent: "auto" }] : [];
      picked = options[0];
    } },
  });
  return el;
}
for (const a of %(page)s) {
  const el = __make(a.tag, a);
  if (a.id) __byId[a.id] = el;
  if (a.name) __byName[a.name] = el;
  if (a.dataset.name) __sections.push(el);
}
const document = {
  getElementById: (id) => __byId[id] || null,
  createElement: (tag) => __make(tag, {}),
  querySelectorAll: (sel) => (sel === ".step" ? __sections : []),
};
class FormData {
  entries() {
    return Object.values(__byName).filter((e) => e.type !== "checkbox").map((e) => [e.name, e.value]);
  }
}
// The server: what .env holds, as /api/onboard/providers reports it.
let __mode = { kind: "local" };
let __providersUp = true;
let __warning = "";
const __env = { batch_provider: "", batch_model: "", tailor_provider: "", tailor_model: "",
                batch_cli: "opencode", handoff_submit_policy: "stop-before-submit",
                handoff_out_dir: "" };
const __posts = [];
async function fetch(url, opts) {
  const answer = (status, body) => ({ ok: status < 400, status, redirected: false,
                                      json: async () => body });
  if (url === "/api/capabilities") return answer(200, { mode: __mode });
  if (url === "/api/onboard/providers") {
    if (!__providersUp) return answer(500, {});
    return answer(200, {
      current: { ...__env },
      api_providers: ["gemini", "openai"].map((name) => ({ name, configured: true })),
      cli_tools: [{ id: "opencode", label: "OpenCode", tier: "free", installed: true, default: true },
                  { id: "claude", label: "Claude Code", tier: "paid", installed: true }],
      submit_policies: [{ id: "stop-before-submit", gloss: "", default: true },
                        { id: "submit-all", gloss: "" }],
    });
  }
  if (url === "/api/onboard/local-config") {
    const body = JSON.parse(opts.body);
    __posts.push(body);
    for (const k of Object.keys(__env)) if (k in body) __env[k] = body[k];
    return answer(200, { ok: true, updated: ["BATCH_CLI"], warning: __warning });
  }
  return answer(404, {});       // the status and saved-config reads: nothing to say here
}
const __settle = () => new Promise((r) => setTimeout(r, 5));
const __set = async (id, value) => { __byId[id].value = value; await __byId[id].fire("change"); };
const __press = async (id) => { await __byId[id].fire("click"); await __settle(); };
const __open = async (name) => { showStep(stepNamed(name)); await __settle(); };
const __review = () => document.getElementById("review").textContent;
"""


def _local_step(scenario: str, before: str = "") -> list:
    """The whole of onboard.js on a stub of onboard.html, so a scenario presses
    the page's own buttons. `before` runs ahead of the script's first requests."""
    parser = _Tags()
    parser.feed(_onboard_html())
    page = []
    for tag, a, _ in parser.tags:
        page.append({"tag": tag, "id": a.get("id"), "name": a.get("name"), "type": a.get("type"),
                     "dataset": ({"name": a["data-name"], "title": a["data-title"],
                                  **({"localOnly": ""} if "data-local-only" in a else {})}
                                 if "data-name" in a else {})})
        if tag == "option":
            select = next(p for p in reversed(page) if p["tag"] == "select")
            select.setdefault("options", []).append([a["value"], a["value"]])
    return _run_node(_LOCAL_STEP_DOM % {"page": json.dumps(page)} + before + "\n" + _onboard_js(),
                     "await __settle();\n" + scenario)


class TestReviewSaysWhatTheLocalStepDidNotSave:
    """The Local settings step is written by its own button and by nothing else,
    while Review listed its agent CLI and Submit policy as if the wizard's Save
    wrote them (#199): a choice made there and left with Next was shown on Review
    and stored nowhere."""

    CHOOSE = """
      await __open("local");
      await __set("local-cli-select", "claude");
      await __set("local-submit-policy", "submit-all");
      __byId["local-handoff-dir"].value = "/work/orders";
    """

    @staticmethod
    def _line(review: str, label: str) -> str:
        return next(ln for ln in review.splitlines() if ln.startswith(label))

    def test_a_choice_left_without_saving_is_marked(self):
        (review,) = _local_step(self.CHOOSE + """
          await __press("next-btn");
          __out.push(__review());
        """)
        assert "Claude Code" in self._line(review, "Agent CLI:")
        assert self._line(review, "Agent CLI:").endswith("not saved")
        assert self._line(review, "At Submit:").endswith("submit-all ⚠ not saved")
        # The folder has no line of its own, so the closing note is where it is said.
        note = review.splitlines()[-1]
        assert "agent CLI, Submit choice and handoff folder" in note
        assert "Save to .env" in note and "Back" in note

    def test_each_control_is_noticed_on_its_own_and_kept(self):
        alone = [("local-provider-select", "openai", "evaluation settings"),
                 ("local-model-input", "model-x", "evaluation settings"),
                 ("local-api-key", "sk-test", "evaluation settings"),
                 ("local-tailor-provider", "openai", "tailoring settings"),
                 ("local-tailor-model", "model-x", "tailoring settings"),
                 ("local-tailor-key", "sk-test", "tailoring settings"),
                 ("local-cli-select", "claude", "agent CLI"),
                 ("local-submit-policy", "submit-all", "Submit choice"),
                 ("local-handoff-dir", "/work/orders", "handoff folder")]
        seen = _local_step("for (const [id, value] of " + json.dumps(alone) + """) {
          await __open("local");
          const was = __byId[id].value;
          await __set(id, value);
          await __press("next-btn");
          const review = __review();
          await __press("back-btn");
          __out.push([review, __byId[id].value]);
          await __set(id, was);
        }""")
        for (control, value, setting), (review, after) in zip(alone, seen, strict=True):
            assert f"Not saved: {setting}. " in review, control
            assert after == value, control

    def test_a_typed_key_is_unsaved_until_the_button(self):
        typed, saved = _local_step("""
          await __open("local");
          await __set("local-provider-select", "openai");
          __byId["local-api-key"].value = "sk-test";
          await __press("next-btn");
          __out.push(__review());
          await __press("back-btn");
          await __press("save-local-btn");
          await __press("next-btn");
          __out.push(__review());
        """)
        assert "Not saved: evaluation settings." in typed and "sk-test" not in typed
        assert "not saved" not in saved.lower()

    def test_a_saved_key_leaves_its_box(self):
        """Left there, the next press wrote it under the provider chosen since,
        over that provider's own key; and emptying the box by hand read as a
        setting not saved."""
        (seen,) = _local_step("""
          await __open("local");
          await __set("local-provider-select", "openai");
          __byId["local-api-key"].value = "sk-test";
          __byId["local-tailor-key"].value = "sk-tailor";
          await __press("save-local-btn");
          const boxes = [__byId["local-api-key"].value, __byId["local-tailor-key"].value];
          await __press("next-btn");
          const review = __review();
          await __press("back-btn");
          await __set("local-provider-select", "gemini");
          await __press("save-local-btn");
          __out.push({boxes, review, posts: __posts});
        """)
        first, second = seen["posts"]
        assert (first["api_key"], first["tailor_api_key"]) == ("sk-test", "sk-tailor")
        assert seen["boxes"] == ["", ""]
        assert "not saved" not in seen["review"].lower()
        assert second["batch_provider"] == "gemini"
        assert (second["api_key"], second["tailor_api_key"]) == ("", "")

    def test_what_is_saved_is_not_marked(self):
        """Nor what the person never chose: a provider spelled by hand in .env
        in a way the list doesn't have, or a stray space, which the button
        trims."""
        walked, saved = _local_step("""
          await __open("local");
          __byId["local-handoff-dir"].value = " ";
          await __press("next-btn");
          __out.push(__review());
        """ + self.CHOOSE + """
          await __press("save-local-btn");
          await __press("next-btn");
          __out.push(__review());
        """, before='__env.batch_provider = "Gemini";')
        assert self._line(walked, "Agent CLI:").endswith("OpenCode — free ✓ installed")
        assert "Claude Code" in self._line(saved, "Agent CLI:")
        for review in (walked, saved):
            assert "not saved" not in review.lower()

    def test_going_back_to_save_finds_the_choices_still_there(self):
        """Review sends the person back to press the button, and showing the step
        reads .env again: that put the old values back, and the button then
        saved those. A setting they did not touch does take what .env says now."""
        (seen,) = _local_step(self.CHOOSE + """
          await __press("next-btn");
          __env.batch_provider = "openai";       // the Provider step's own save
          await __press("back-btn");
          await __press("save-local-btn");
          await __press("next-btn");
          __out.push({post: __posts[0], review: __review()});
        """)
        assert seen["post"]["batch_cli"] == "claude"
        assert seen["post"]["handoff_submit_policy"] == "submit-all"
        assert seen["post"]["handoff_out_dir"] == "/work/orders"
        assert seen["post"]["batch_provider"] == "openai"
        assert "not saved" not in seen["review"].lower()

    def test_a_provider_keeps_its_own_model(self):
        """An unsaved provider beside a model read from .env would be a pair
        nobody chose."""
        (seen,) = _local_step("""
          await __open("local");
          await __set("local-provider-select", "openai");
          Object.assign(__env, {batch_provider: "gemini", batch_model: "gemini-x"});
          await __open("local");
          __out.push([__byId["local-provider-select"].value, __byId["local-model-input"].value]);
        """)
        assert seen == ["openai", ""]

    def test_settings_that_could_not_be_read_are_not_listed_as_saved(self):
        """The controls then hold the page's first options, not this copy's: no
        answer to list, and none to keep over what a later read brings."""
        review, provider = _local_step("""
          __env.batch_provider = "openai";
          await __open("local");
          __byId["local-api-key"].value = "sk-test";
          await __press("next-btn");
          __out.push(__review());
          __providersUp = true;
          await __press("back-btn");
          __out.push(__byId["local-provider-select"].value);
        """, before="__providersUp = false;")
        for label in ("Agent CLI:", "At Submit:"):
            assert self._line(review, label).endswith("(couldn't read what's saved)")
        assert provider == "openai"

    def test_the_owner_is_told_nothing_of_a_step_they_do_not_have(self):
        (review,) = _local_step("""
          await __open("review");
          __out.push(__review());
        """, before='__mode = {kind: "owner", refused_fields: {}}; __env.batch_cli = "claude";')
        assert "Agent CLI" not in review and "At Submit" not in review
        assert ".env" not in review and "not saved" not in review.lower()

    def test_the_save_says_what_the_server_warned_of(self):
        """A handoff folder that could not be created came back as a plain
        green "Saved"."""
        warned, clean = _local_step("""
          const said = () => ({text: __byId["local-save-msg"].textContent,
                               kind: __byId["local-save-msg"].className});
          await __open("local");
          __warning = "couldn't create /work/orders";
          await __press("save-local-btn");
          __out.push(said());
          __warning = "";
          await __press("save-local-btn");
          __out.push(said());
        """)
        assert warned["text"].startswith("Saved to .env (BATCH_CLI).")
        assert warned["text"].endswith("Note: couldn't create /work/orders")
        assert warned["kind"] == "action-msg warn"
        assert "Note" not in clean["text"] and clean["kind"] == "action-msg ok"

    def test_every_control_on_the_step_is_compared(self):
        """One added to the step and not to LOCAL_SETTINGS would be lost on
        leaving it with nothing said."""
        controls = {a["id"] for tag, a, ancestors in _wizard_tags().tags
                    if tag in ("input", "select", "textarea")
                    and any(x.get("data-name") == "local" for x in ancestors)}
        block = re.search(r"^const LOCAL_SETTINGS = \{(.*?)^\};", _onboard_js(), re.S | re.M)
        assert block, "LOCAL_SETTINGS did not parse"
        assert controls == set(re.findall(r'"(local-[\w-]+)"', block.group(1)))


_BOARD_KEY_DOM = """
const __hint = { hidden: true, textContent: "" };
const document = { getElementById: (id) => (id === "board-key-hint" ? __hint : null) };
const form = { querySelector: (sel) => (sel.startsWith("select")
  ? { textContent: "Gemini (free tier)" } : { value: "gemini" }) };
let providerKeyOnFile = null;
"""


def _board_key(scenario: str) -> list:
    js = _onboard_js()
    decls = _declarations(js, ("pageMode", "ownerPage", "boardProviders"))
    funcs = "\n".join(_js_function(n, js) for n in ("providerLabel", "showBoardKey"))
    return _run_node(_BOARD_KEY_DOM + decls + "\n" + funcs, scenario)


class TestWhichKeyTheBoardUses:
    """The hint under the Provider step's key field says which key the board
    uses — and must not say the cloud has one because the board does. Leaving
    that step writes the typed key to the board's .env before the Save, so a
    Save refused or abandoned after it left the board keyed and the repo not:
    the hint said "already has the key you saved before" and the Save then
    refused for want of one."""

    @staticmethod
    def _hints(board: dict) -> dict:
        seen = _board_key(f"""
          pageMode = {{kind: "owner"}};
          boardProviders = [Object.assign({{name: "gemini"}}, {json.dumps(board)})];
          for (const onFile of [true, null, false]) {{
            providerKeyOnFile = onFile;
            showBoardKey();
            __out.push({{onFile, hidden: __hint.hidden, text: __hint.textContent}});
          }}
        """)
        assert not any(s["hidden"] for s in seen)
        return {s["onFile"]: s["text"] for s in seen}

    def test_a_board_key_with_none_on_github_asks_for_it_again(self):
        hints = self._hints({"configured": True, "admin_key": False})
        assert "already has the Gemini key you saved before" in hints[True]
        assert hints[None] == hints[True], "a repo we could not read is not 'none'"
        assert "saved before" not in hints[False]
        assert "your copy's GitHub doesn't have one yet" in hints[False]
        assert "type it again" in hints[False]

    def test_the_admins_key_with_none_on_github_says_one_is_needed(self):
        hints = self._hints({"configured": True, "admin_key": True})
        for text in hints.values():
            assert text.startswith("This board uses the Gemini key whoever runs this server set")
        assert "has no AI key yet, so type yours" in hints[False]
        assert "has no AI key yet" not in hints[True] and hints[None] == hints[True]

    def test_no_key_on_the_board_is_unchanged(self):
        hints = self._hints({"configured": False, "admin_key": False})
        assert hints[False] == ("This board has no Gemini key yet, so the one you type here "
                                "is what the board uses.")
        assert "can't be read back" in hints[True]

    def test_only_the_owners_page_says_it(self):
        (seen,) = _board_key("""
          pageMode = {kind: "local"};
          boardProviders = [{name: "gemini", configured: true}];
          providerKeyOnFile = false;
          showBoardKey();
          __out.push({hidden: __hint.hidden, text: __hint.textContent});
        """)
        assert seen == {"hidden": True, "text": ""}

    def test_the_hosted_key_sentence_leaves_which_key_to_this_hint(self):
        """Where the person's key is saved is true in every case; what the
        board uses it for is not, since the admin's key stays in charge where
        there is one — which only #board-key-hint can say."""
        m = re.search(r'id="provider-key-hint">.*?<span data-hosted="([^"]+)"', _onboard_html(),
                      re.S)
        assert m, "the Provider step's hosted key sentence moved"
        assert "saved on this board" in m.group(1) and "GitHub secret" in m.group(1)
        assert "AI features" not in m.group(1) and "uses" not in m.group(1)


# ── ▶ Run now and the re-check, run under node ───────────────────────────────

_RUN_STUB = """
let CAPS = {};
const runBtn = { disabled: false };
const actionMsg = { hidden: true };
let __said = null;
function showAction(text, kind) { __said = { text, kind }; actionMsg.hidden = false; }
let __confirmed = true;
let __asked = null;
function confirm(text) { __asked = text; return __confirmed; }
const __calls = [];
let __answers = {};
async function fetch(url, opts) {
  __calls.push(`${(opts || {}).method || "GET"} ${url}`);
  return __answers[url]();
}
const __json = (status, body, redirected = false) => () => (
  {ok: status < 400, status, redirected, json: async () => body});
const __state = () => ({ said: __said, asked: __asked, calls: __calls.slice(),
                         disabled: runBtn.disabled, hidden: actionMsg.hidden });
"""


# What fetch throws when a request never reaches the board.
_NO_ANSWER = "() => { throw new TypeError('Failed to fetch'); }"
_UNREACHABLE = ("Couldn't reach the board — check your connection, or reload the page to sign "
                "in again, then try again.")


def _run_now(scenario: str) -> list:
    js = _js()
    decls = _declarations(js, ("RUN_STARTED", "SIGNED_OUT", "UNREACHABLE"))
    funcs = "\n".join(_js_function(n, js) for n in ("localWhen", "runBusyText",
                                                     "runConfirmText", "hostedMode",
                                                     "requestFailedText", "startCloudRun"))
    return _run_node(_RUN_STUB + decls + "\n" + funcs, scenario)


_LAST = ('{created_at: "2026-12-07T12:00:00Z", started_at: "2026-12-07T12:00:00Z", '
         'updated_at: "2026-12-07T12:31:00Z", conclusion: "success", minutes: 31, url: "u"}')
_IDLE = f'__json(200, {{busy: [], detail: "", last: {_LAST}, monthly_minutes: 2000}})'


class TestRunNow:
    """The page asks what is in the way and what the last run took before it
    starts one, and says both in words; the server refuses the same things."""

    def test_a_server_that_cannot_start_one_says_so_on_the_click(self):
        (seen,) = _run_now("""
          CAPS = {features: {run_daily: {available: false,
                  message: "This server can't start a search yet. Ask whoever runs this server."}}};
          await startCloudRun();
          __out.push(__state());
        """)
        assert seen["said"] == {"text": "This server can't start a search yet. Ask whoever runs "
                                        "this server.", "kind": "error"}
        assert seen["calls"] == [] and seen["asked"] is None

    def test_the_confirmation_says_when_the_last_run_ended_and_what_it_took(self):
        (seen,) = _run_now(f"""
          __answers = {{"/api/run/status": {_IDLE},
                        "/api/run": __json(200, {{ok: true, workflow: "daily-pipeline.yml"}})}};
          await startCloudRun();
          __out.push({{...__state(), when: new Date("2026-12-07T12:31:00Z").toLocaleString()}});
        """)
        assert seen["asked"] == (
            "Search for new jobs now? This starts a run on GitHub, like the daily one. Your "
            f"last run finished {seen['when']} and took about 31 minutes of your GitHub "
            "account's 2,000 free minutes a month. New roles show up here after the next "
            "Refresh.")
        assert seen["calls"] == ["GET /api/run/status", "POST /api/run"]
        assert seen["said"] == {"text": "Started on GitHub. New roles show up here after it "
                                        "finishes and the board refreshes.", "kind": "ok"}
        assert seen["disabled"] is False

    @pytest.mark.parametrize("last, part", [
        ("null", "A run usually takes 10 minutes to 2 hours of your GitHub account's 2,000 "
                 "free minutes a month."),
        ('{updated_at: "2026-12-07T12:31:00Z", conclusion: "failure", minutes: null}',
         "failed"),
        ('{updated_at: "2026-12-07T12:31:00Z", conclusion: "cancelled", minutes: 1}',
         "was cancelled"),
    ])
    def test_the_confirmation_without_a_full_last_run(self, last, part):
        (seen,) = _run_now(f"""
          __answers = {{"/api/run/status": __json(200, {{busy: [], last: {last},
                                                         monthly_minutes: 2000}}),
                        "/api/run": __json(200, {{ok: true}})}};
          await startCloudRun();
          __out.push(__state());
        """)
        assert part in seen["asked"]

    def test_the_minutes_are_the_servers_figure_or_none(self):
        """The account's monthly minutes come from the server (the digest's
        MONTHLY_MINUTES); without them the page names no number of its own."""
        (seen,) = _run_now("""
          __answers = {"/api/run/status": __json(200, {busy: [], last: null}),
                       "/api/run": __json(200, {ok: true})};
          await startCloudRun();
          __out.push(__state());
        """)
        assert "your GitHub account's free minutes." in seen["asked"]
        assert not re.search(r"\d,?\d{3}", seen["asked"])

    def test_a_run_in_the_way_is_named_with_when_it_began_and_nothing_is_asked(self):
        (seen,) = _run_now("""
          __answers = {"/api/run/status": __json(200, {
            detail: "A search is already running on GitHub — its new roles arrive here after "
                    + "the next Refresh.",
            busy: [{workflow: "daily-pipeline.yml", status: "in_progress",
                    created_at: "2026-12-08T12:00:00Z", url: "u"}], last: null})};
          await startCloudRun();
          __out.push({...__state(), when: new Date("2026-12-08T12:00:00Z").toLocaleString()});
        """)
        assert seen["said"]["text"] == (
            "A search is already running on GitHub — its new roles arrive here after the next "
            f"Refresh. (started {seen['when']})")
        assert seen["said"]["kind"] == "error"
        assert seen["asked"] is None and seen["calls"] == ["GET /api/run/status"]

    def test_saying_no_starts_nothing(self):
        (seen,) = _run_now(f"""
          __confirmed = false;
          __answers = {{"/api/run/status": {_IDLE}}};
          await startCloudRun();
          __out.push(__state());
        """)
        assert seen["calls"] == ["GET /api/run/status"] and seen["hidden"] is True

    def test_a_run_that_slipped_in_between_is_the_409s_sentence(self):
        (seen,) = _run_now(f"""
          __answers = {{"/api/run/status": {_IDLE},
                        "/api/run": __json(409, {{detail: "Your status changes are being saved "
                          + "to GitHub right now — try again in a minute or two.",
                          busy: [{{workflow: "edit-tracker.yml", status: "pending",
                                   created_at: "2026-12-08T12:00:00Z", url: ""}}]}})}};
          await startCloudRun();
          __out.push(__state());
        """)
        assert seen["said"]["text"].startswith("Your status changes are being saved")
        assert "(queued " in seen["said"]["text"] and seen["said"]["kind"] == "error"

    @pytest.mark.parametrize("answers", [
        '{"/api/run/status": __json(200, {}, true)}',
        f'{{"/api/run/status": {_IDLE}, "/api/run": __json(200, {{}}, true)}}',
    ], ids=["status", "start"])
    def test_a_sign_in_page_is_never_read_as_an_answer(self, answers):
        (seen,) = _run_now(f"""
          __answers = {answers};
          await startCloudRun();
          __out.push(__state());
        """)
        assert seen["said"] == {"text": "You may have been signed out — reload this page.",
                                "kind": "error"}

    def test_a_failed_status_check_starts_nothing(self):
        (seen,) = _run_now("""
          __answers = {"/api/run/status": __json(502, {detail: "Couldn't check your runs on "
                       + "GitHub — try again in a few minutes."})};
          await startCloudRun();
          __out.push(__state());
        """)
        assert seen["said"]["text"].startswith("Couldn't check your runs on GitHub")
        assert seen["calls"] == ["GET /api/run/status"] and seen["asked"] is None

    @pytest.mark.parametrize("answers", [
        f'{{"/api/run/status": {_NO_ANSWER}}}',
        f'{{"/api/run/status": {_IDLE}, "/api/run": {_NO_ANSWER}}}',
    ], ids=["status", "start"])
    def test_a_request_that_never_reached_the_board_is_said_in_words(self, answers):
        """Behind the sign-in proxy a fetch that throws is most often an
        expired session; the browser's "Failed to fetch" says nothing to the
        owner. Locally it is the error's own text, as before."""
        hosted, local = _run_now(f"""
          CAPS = {{mode: {{kind: "owner"}}}};
          __answers = {answers};
          await startCloudRun();
          __out.push(__state());
          CAPS = {{}};
          await startCloudRun();
          __out.push(__state());
        """)
        assert hosted["said"] == {"text": _UNREACHABLE, "kind": "error"}
        assert local["said"] == {"text": "Failed to fetch", "kind": "error"}
        assert hosted["disabled"] is False

    def test_the_boards_own_refusal_is_still_its_sentence_hosted(self):
        (seen,) = _run_now("""
          CAPS = {mode: {kind: "owner"}};
          __answers = {"/api/run/status": __json(502, {detail: "Couldn't check your runs on "
                       + "GitHub — try again in a few minutes."})};
          await startCloudRun();
          __out.push(__state());
        """)
        assert seen["said"]["text"].startswith("Couldn't check your runs on GitHub")

    def test_the_add_job_form_says_the_same_words(self):
        """One sentence for a request that never reached the board, whichever
        button a hosted board shows sent it: Add-Job's, an apply kit's, a
        status write's, Refresh's and Push's, all through the same helper —
        and a sign-in page is never read as Refresh's or Push's answer."""
        js = _js()
        assert "setAddJobStatus(requestFailedText(err)" in js
        assert "requestFailedText(e," in _js_function("kitFetch", js)
        assert "showAction(requestFailedText(e)" in _js_function("changeStatus", js)
        for button in ("refreshBtn", "els.pushBtn"):
            start = js.index(f'{button}.addEventListener("click"')
            handler = js[start:js.index("\n});\n", start)]
            assert "showAction(requestFailedText(e)" in handler, button
            assert "String(e.message" not in handler, button
        assert "throw new Error(SIGNED_OUT)" in _js_function("postAction", js)
        assert js.count("Couldn't reach the board") == 1


def _recheck_text(scenario: str) -> list:
    js = _js()
    return _run_node(_js_function("recheckDoneText", js), scenario)


class TestRecheckSays:
    def test_indeed_left_to_the_daily_and_discards_to_push(self):
        (said,) = _recheck_text("""
          __out.push(recheckDoneText({ok: true, checked: 5, discarded: 2, indeed_unchecked: 3}));
        """)
        assert said == ("Liveness re-check: 2 closed postings marked Discarded (of 5 checked). "
                        "3 Indeed roles not checked — this server can't check Indeed; the "
                        "daily run does. Press Push to send those Discards to your cloud copy.")

    def test_one_discard_is_that_discard(self):
        """Named rather than "them", which after the Indeed caveat read as the
        Indeed roles."""
        (said,) = _recheck_text("""
          __out.push(recheckDoneText({ok: true, checked: 5, discarded: 1, indeed_unchecked: 3}));
        """)
        assert said.endswith("the daily run does. Press Push to send that Discard to your "
                             "cloud copy.")

    def test_nothing_discarded_asks_for_no_push(self):
        (said,) = _recheck_text("""
          __out.push(recheckDoneText({ok: true, checked: 4, discarded: 0, indeed_unchecked: 1}));
        """)
        assert said == ("Liveness re-check: 4 roles confirmed still open. 1 Indeed role not "
                        "checked — this server can't check Indeed; the daily run does.")

    def test_nothing_checked_is_not_nothing_open(self):
        """A board whose roles are all on Indeed checks none of them, and "0
        roles confirmed still open" read as "none of my roles are open". It
        says nothing was checked, then why."""
        (said,) = _recheck_text("""
          __out.push(recheckDoneText({ok: true, checked: 0, discarded: 0, unverifiable: 1,
                                      indeed_unchecked: 2}));
        """)
        assert said == ("Liveness re-check: no roles could be checked. 1 skipped (can't verify "
                        "automatically, e.g. Glassdoor), 2 Indeed roles not checked — this "
                        "server can't check Indeed; the daily run does.")

    def test_nothing_due_is_not_all_open(self):
        """Nothing checked and nothing in the way: every Evaluated role was
        checked within RECHECK_MIN_AGE_HOURS, or there are none. "all 0 roles
        still open" claimed a result it did not have."""
        (said,) = _recheck_text("""
          __out.push(recheckDoneText({ok: true, checked: 0, discarded: 0}));
        """)
        assert said == "Liveness re-check: no roles were due for a check."

    @pytest.mark.parametrize("error, said", [
        ("network down", "Liveness re-check failed: network down."),
        # The hosted board's sentence, the server's own, is said as it is.
        (server._RECHECK_FAILED_HOSTED, server._RECHECK_FAILED_HOSTED),
    ])
    def test_a_failure_says_what_was_kept(self, error, said):
        (text,) = _recheck_text(f"""
          __out.push(recheckDoneText({{ok: false, error: {json.dumps(error)}, discarded: 1}}));
        """)
        assert text == (f"{said} 1 closed posting marked Discarded before it stopped. "
                        "Press Push to send that Discard to your cloud copy.")

    @staticmethod
    def _start(scenario: str) -> list:
        js = _js()
        return _run_node(
            _RUN_STUB + "const recheckUi = {btn: {disabled: false}};\n"
            "let __polled = 0;\nfunction pollRecheck() { __polled += 1; }\n"
            + _declarations(js, ("SIGNED_OUT", "UNREACHABLE")) + "\n"
            + "\n".join(_js_function(n, js) for n in ("hostedMode", "requestFailedText",
                                                        "startRecheck")), scenario)

    def test_a_server_that_cannot_check_says_so_on_the_click(self):
        (seen,) = self._start("""
          CAPS = {features: {recheck: {available: false,
                  message: "This server can't check your roles yet."}}};
          await startRecheck();
          __out.push(__state());
        """)
        assert seen["said"] == {"text": "This server can't check your roles yet.",
                                "kind": "error"}
        assert seen["calls"] == []

    def test_a_request_that_never_reached_the_board_is_said_in_words(self):
        hosted, local = self._start(f"""
          __answers = {{"/api/recheck-liveness": {_NO_ANSWER}}};
          CAPS = {{mode: {{kind: "owner"}}}};
          await startRecheck();
          __out.push({{...__state(), polled: __polled}});
          CAPS = {{}};
          await startRecheck();
          __out.push({{...__state(), polled: __polled}});
        """)
        assert hosted["said"] == {"text": _UNREACHABLE, "kind": "error"}
        assert local["said"]["text"] == "Failed to fetch"
        assert hosted["polled"] == 0

    def test_a_sign_in_page_is_never_read_as_started(self):
        (seen,) = self._start("""
          CAPS = {mode: {kind: "owner"}};
          __answers = {"/api/recheck-liveness": __json(200, {}, true)};
          await startRecheck();
          __out.push({...__state(), polled: __polled});
        """)
        assert seen["said"] == {"text": "You may have been signed out — reload this page.",
                                "kind": "error"}
        assert seen["polled"] == 0


def _push_text(result: str) -> list:
    js = _js()
    return _run_node(_js_function("pushDoneText", js), f"__out.push(pushDoneText({result}));")


class TestPushSays:
    def test_a_push_queued_behind_a_run_says_what_to_watch_for(self):
        """Its Edit Tracker waits on GitHub, where a run started from outside
        the board cancels it while the board keeps showing the changes: the
        server's sentence is the only thing that says so."""
        (said,) = _push_text('{pushed: 2, saved_locally: 0, unresolved: 0, save_failed: 0, '
                             'queued_behind: "Your changes wait on GitHub until the search '
                             'running there now finishes."}')
        assert said == {"text": "Pushed 2 changes to the cloud tracker. They stay shown here and "
                                "will appear in the tracker after the next pipeline run. Your "
                                "changes wait on GitHub until the search running there now "
                                "finishes.", "kind": "ok"}

    def test_it_says_which_card_the_pull_took_off_the_board(self):
        """Push pulls first, and that can take a card off as a Refresh does
        (#328). The server words it; the page only sets it as text."""
        (said,) = _push_text('{pushed: 0, saved_locally: 1, unresolved: 0, save_failed: 0, '
                             'taken_off: "Took <b>Acme</b> — Eng off the board."}')
        assert said == {"text": "Saved 1 change on this board — roles the cloud tracker doesn't "
                                "have yet. Took <b>Acme</b> — Eng off the board.", "kind": "ok"}

    def test_and_so_does_a_refresh(self):
        js = _js()
        handler = js[js.index('refreshBtn.addEventListener("click"'):]
        said = _run_node(
            "let refresh; const refreshBtn = { addEventListener: (_, f) => { refresh = f; } };\n"
            'const postAction = async () => ({ run_id: 7, taken_off: "Only <b>Acme</b> is kept." });\n'
            "const loadJobs = async () => {}, showAction = (...said) => __out.push(said);\n"
            + handler[:handler.index("\n});\n") + 5], "await refresh();")
        assert said[-1] == ["Loaded results from run #7. Only <b>Acme</b> is kept.", "ok"]

    @pytest.mark.parametrize("answer, said", [
        ("push: {pushed: 1, saved_locally: 0, unresolved: 0, save_failed: 0}, kept_statuses: 1",
         ["Loaded results from run #7. Kept 1 status you set on roles the cloud just picked up. Pushed 1 change to "
          "the cloud tracker. They stay shown here and will appear in the tracker after the next pipeline run.", "ok"]),
        ('push_waits: "They go next time.", requeued: 1',
         ["Loaded results from run #7. 1 change you pushed or saved earlier didn't stick and is pending again — press "
          "Push to send it. They go next time.", "ok"])])
    def test_a_refresh_that_sends_says_what_went(self, answer, said):
        js = _js()
        handler = js[js.index('refreshBtn.addEventListener("click"'):]
        out = _run_node(
            "let refresh; const refreshBtn = { addEventListener: (_, f) => { refresh = f; } };\n"
            f"const postAction = async () => ({{ run_id: 7, {answer} }});\n"
            "const loadJobs = async () => {}, showAction = (...said) => __out.push(said);\n"
            + _js_function("pushDoneText", js) + "\n" + handler[:handler.index("\n});\n") + 5], "await refresh();")
        assert out[-1] == said

    def test_it_says_how_many_did_not_fit(self):
        (said,) = _push_text('{pushed: 366, saved_locally: 0, unresolved: 0, save_failed: 0, left: 84}')
        assert "84 more are left for the next Push" in said["text"]

    def test_nothing_sent_does_not_say_the_card_is_missing(self):
        """The change was dropped because the job is open again: its card is
        there, and the page said no row matched."""
        (said,) = _push_text('{pushed: 0, saved_locally: 0, unresolved: 0, save_failed: 0}')
        assert said == {"kind": "", "text": "Nothing pushed — none of the waiting changes fits a "
                                            "card in the cloud tracker any more."}

    def test_a_push_with_nothing_ahead_says_nothing_more(self):
        (said,) = _push_text('{pushed: 1, saved_locally: 0, unresolved: 0, save_failed: 0}')
        assert said["text"] == ("Pushed 1 change to the cloud tracker. They stay shown here and "
                                "will appear in the tracker after the next pipeline run.")


# ── the apply kit (app.js's kit section) ────────────────────────────────────

def _kit_js() -> str:
    """app.js's kit section, from its banner to interview prep's."""
    js = _js()
    return js[js.index("// ── Apply kit"):js.index("// ── Interview prep")]


def _prep_js() -> str:
    """app.js's interview prep section, from its banner to the boot lines."""
    js = _js()
    return js[js.index("// ── Interview prep"):js.index("// Boot: populate capabilities")]


def _js_block(start: str, js: str) -> str:
    """A multi-line top-level declaration, from `start` to its `};` at column 0."""
    i = js.index(start)
    return js[i:js.index("\n};\n", i) + 3]


def _object_pairs(literal: str) -> dict[str, str]:
    """`{ a: x, b: y || "" }` → {"a": "x", "b": 'y || ""'}: a flat object
    literal's keys and the expressions they are given, whitespace collapsed."""
    pairs = {}
    for part in re.split(r",\s*(?=\w+\s*:)", literal.strip().strip("{}")):
        if ":" in part:
            key, expr = part.split(":", 1)
            pairs[key.strip()] = re.sub(r"\s+", " ", expr).strip()
    return pairs


class TestTheKitButtonIsTheOwners:
    """A hosted board's owner loses #skill-actions (its route is a CLI skill
    run) and keeps the apply kit, so the kit's button must not sit inside it:
    hiding a container hides everything in it, whatever the server said."""

    def test_it_is_in_the_report_header_outside_skill_actions(self):
        page = _page()
        chain = {i for _, i in page.ancestors["kit-btn"]}
        assert "report-pane" in chain and "skill-actions" not in chain
        for companion in ("kit-panel", "kit-unavailable"):
            around = {i for _, i in page.ancestors[companion]}
            assert "report-pane" in around, companion
            assert not around & {"skill-actions", "skill-panel"}, companion

    def test_no_control_sits_inside_another(self):
        """A control inside another the server can hide is hidden with it, for
        callers the server allows it: the general form of the rule above."""
        page = _page()
        for control in server._CONTROL_ROUTES:
            nested = {i for _, i in page.ancestors[control]} & set(server._CONTROL_ROUTES)
            assert not nested, f"#{control} sits inside {sorted(nested)}"

    def test_it_is_held_to_the_request_it_makes(self):
        assert server._CONTROL_ROUTES["kit-btn"] == ("POST", "/api/kit/build")
        start = _js_function("startKitBuild")
        assert 'kitFetch("/api/kit/build", {' in start and 'method: "POST"' in start

    def test_its_panel_and_its_reason_go_with_it(self):
        pairs = dict(re.findall(r'"([\w-]+)":\s*\[([^\]]*)\]', _js_const("MODE_COMPANIONS")))
        assert set(re.findall(r'"([^"]+)"', pairs.get("kit-btn", ""))) == {"kit-panel",
                                                                           "kit-unavailable"}

    def test_the_paths_it_reads_are_routes(self):
        paths = {r.path for r in server.app.routes}
        kit = _kit_js()
        assert "`/api/kit/${encodeURIComponent(String(job.num))}?${query}`" in kit
        assert "`/api/tasks/${encodeURIComponent(taskId)}`" in kit
        assert {"/api/kit/{num}", "/api/tasks/{task_id}", "/api/kit/build"} <= paths
        # Downloads are the server's own URLs, never built here.
        assert 'url.startsWith("/api/kit/file/")' in kit and "/api/kit/file/{key}/{kind}" in paths

    def test_no_text_in_the_kit_goes_in_as_markup(self):
        """The letter, the answers, the role and every note are written by a
        model, a tracker cell or the server; the kit section sets text only.
        (The node tests below run it on a DOM whose innerHTML throws.)"""
        code = re.sub(r"^\s*//.*$", "", _kit_js(), flags=re.M)
        assert "innerHTML" not in code

    def test_the_watch_outlasts_what_the_server_allows_a_build(self):
        """A kit is the résumé's AI calls — one, plus one per trim round when a
        render spills past a page (resume_content._build's default, which the
        kit's build uses) — and the letter's one, each given LLM_JOB_BUDGET by
        the server plus the request in flight (LLM_TIMEOUT), before the renders.
        A shorter watch abandons builds that finish."""
        import inspect
        from pipeline import batch_evaluate, resume_content
        trims = inspect.signature(resume_content._build).parameters["trim_rounds"].default
        calls = (1 + trims) + 1
        assert calls == 3, "the kit's call count changed: re-check the watch's comment"
        line = _js_const("KIT_WATCH_MS")
        ms = eval(line.split("=", 1)[1].strip().rstrip(";"), {})  # noqa: S307
        per_call = batch_evaluate._llm_job_budget() + batch_evaluate._llm_timeout()
        assert ms / 1000 >= calls * per_call


class TestTheKitSendsTheRowAsAStatusWriteDoes:
    """A tab left open across a Refresh holds numbers the Refresh gave to
    other rows; the identity sent beside the number is what lets the server
    refuse to build — and pay for — a stranger's kit."""

    def test_the_identity_is_the_one_a_status_write_sends(self):
        js = _js()
        change = js[js.index("async function changeStatus("):js.index("function updatePushButton(")]
        sent = _object_pairs(re.search(r"JSON\.stringify\((\{[^}]*\})\)", change).group(1))
        ident = _object_pairs(re.search(r"return (\{[^}]*\});", _js_function("rowIdentity")).group(1))
        expected = {k: v for k, v in sent.items() if k not in ("num", "status")}
        assert ident == expected

    def test_the_build_sends_every_field_the_server_reads_and_no_other(self):
        start = _js_function("startKitBuild")
        body = re.search(r"JSON\.stringify\((\{.*?\})\),\n", start, re.S).group(1)
        assert "...rowIdentity(job)" in body
        keys = set(_object_pairs(body.replace("...rowIdentity(job),", ""))) | set(
            _object_pairs(re.search(r"return (\{[^}]*\});", _js_function("rowIdentity")).group(1)))
        assert keys == set(server.KitBuildRequest.model_fields)

    def test_the_reads_take_the_identity_as_their_query(self):
        import inspect
        ident = set(_object_pairs(re.search(r"return (\{[^}]*\});",
                                            _js_function("rowIdentity")).group(1)))
        for route in (server.kit_view, server.handoff_role_prompt):
            assert ident <= set(inspect.signature(route).parameters), route.__name__
        assert "new URLSearchParams(rowIdentity(job))" in _js_function("loadKit")
        assert "new URLSearchParams(rowIdentity(selectedJob))" in _js_function("handoffRolePrompt")


# ── the day's applications ───────────────────────────────────────────────────

class TestTheReadyList:
    """What pipeline/packets.py got ready, as a list of its own, which the daily
    message links to as /#ready."""

    def _rows(self, scenario, hash_=""):
        js = _js()
        program = "\n".join([
            f"const location = {{ hash: {json.dumps(hash_)} }};",
            _declarations(js, ["view", "ACTIONED_STATUSES"]),
            "let sortKey = 'score_value', sortDir = -1, hideActioned = true;",
            "const els = { filter: { value: '' }, statusFilter: { value: '' } };",
            *(_js_function(n, js) for n in ("gated", "packetOf", "readyRank", "visibleRows")),
            "const applicationOf = (j) => j.application || '';",
            """let JOBS = [
              { num: 1, company: "A", score_value: 4.1, status_canonical: "Evaluated", packet: "ready" },
              { num: 2, company: "B", score_value: 4.9, status_canonical: "Evaluated", packet: "ask" },
              { num: 3, company: "C", score_value: 4.8, status_canonical: "Evaluated", packet: "" },
              { num: 4, company: "D", score_value: 4.5, status_canonical: "Evaluated", packet: "ready" },
              { num: 5, company: "E", score_value: 4.7, status_canonical: "Applied", packet: "ready" }];
            const nums = () => visibleRows().map((j) => j.num);"""])
        return _run_node(program, scenario)

    def test_the_link_opens_it_best_first_with_decisions_last(self):
        assert self._rows("__out.push(view, nums());", "#ready") == ["ready", [4, 1, 2]]

    def test_the_whole_table_is_what_opens_otherwise(self):
        assert self._rows("__out.push(view, nums());") == ["table", [2, 3, 4, 1]]

    def test_an_application_left_to_the_person_is_listed_with_those_to_do_by_hand(self):
        """After the forms that wait for them, and with the packets."""
        assert self._rows("""JOBS[0].application = "open"; JOBS[1].application = "by hand"; JOBS[2].application = "ready";
                             __out.push(nums());""", "#ready") == [[3, 1, 2, 4]]

    def test_one_that_goes_by_itself_comes_after_those_that_wait_for_a_yes(self):
        assert self._rows("""for (const j of JOBS.slice(0, 4)) j.application = "ready";
                             JOBS[1].application_goes = true; __out.push(nums());""", "#ready") == [[3, 4, 1, 2]]

    @pytest.mark.parametrize("state,opens", [("by hand", "kit"), ("", "kit"), ("ready", "card")])
    def test_and_opens_on_its_kit(self, state, opens):
        opened = _js_function("openReport")
        body = opened[opened.index("  // From the day's list"):opened.index("  await showReportBody")]
        got = _run_node("\n".join([
            "const view = 'ready', applicationOf = (j) => j.application, MODE_OFF = 'off';",
            "const kitUi = { btn: { hidden: false, classList: { contains: () => false } } };",
            "const openApplication = () => __out.push('card'), openKit = () => __out.push('kit');"]),
            f"const job = {{ application: {json.dumps(state)} }};\n{body}")
        assert got == [opens]

    def test_a_role_marked_applied_leaves_at_once(self):
        assert self._rows("""JOBS[3].status_canonical = "Applied"; __out.push(nums());""", "#ready") == [[1, 2]]

    def test_the_page_has_the_button_and_opens_the_kit_from_the_list(self):
        assert re.search(r'<button id="view-ready"[^>]* hidden>',
                         (STATIC / "index.html").read_text(encoding="utf-8"))
        opened = _js_function("openReport")
        assert 'view === "ready"' in opened and "openKit(job)" in opened and "MODE_OFF" in opened


# ── the apply kit, run under node ────────────────────────────────────────────

_KIT_FUNCTIONS = (
    "kitEl", "rowIdentity", "sameRowNow", "kitFeature", "kitBlockedSentence", "kitSetupLink",
    "applyKitFeature", "kitFetch", "kitRefusal", "followRefusal", "kitRefused",
    "showKitMessage", "watchTask", "kitElapsed", "showTaskProgress", "showKitProgress",
    "applyKitButtons", "resetKit", "openKit", "loadKit", "startKitBuild", "watchKitBuild", "kitField",
    "finishKitBuild", "renderKit", "kitHead", "kitActions", "httpUrl", "kitDownload",
    "kitCopyButton", "kitSection", "kitQuestions", "showKitQuestion", "editKitQuestion",
    "saveKitAnswer", "kitFacts", "kitSections", "kitFinish", "finishKit", "toggleKit",
    "scoreClass",
    "setupCanFix", "hostedMode", "kitBlocked", "requestFailedText",
)
_KIT_DECLS = ("KIT_BTN_TITLE", "TASK_POLL_MS", "KIT_WATCH_MS", "TASK_POLL_MISSES",
              "KIT_TAILOR_CONFIRM", "SCORE_LINES", "SIGNED_OUT", "UNREACHABLE", "MODE_OFF", "KitUnreached")

_KIT_DOM = """
function __el(tag) {
  const classes = new Set();
  const listeners = {};
  return {
    tagName: tag, hidden: false, disabled: false, className: "", title: "", href: "",
    target: "", rel: "", type: "", value: "", children: [], attrs: {}, _text: "",
    get textContent() { return this._text + this.children.map((c) => c.textContent).join(""); },
    set textContent(v) { this._text = String(v); this.children = []; },
    // Model text through innerHTML is the one thing the kit must never do.
    set innerHTML(v) { throw new Error("innerHTML set to " + JSON.stringify(v)); },
    classList: { add: (c) => classes.add(c), contains: (c) => classes.has(c) },
    appendChild(c) { this.children.push(c); return c; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    addEventListener(t, fn) { (listeners[t] ||= []).push(fn); },
    async click() { for (const fn of listeners.click || []) await fn(); },
  };
}
const __els = {};
const document = {
  getElementById: (id) => (__els[id] ||= Object.assign(__el("x"), { id, title: "the kit" })),
  createElement: (tag) => __el(tag),
};
const __timers = [];
function setTimeout(fn) { __timers.push(fn); }
async function __drain(n) { for (let k = 0; k < n && __timers.length; k++) await __timers.shift()(); }
const __settle = async () => { for (let k = 0; k < 20; k++) await new Promise((r) => setImmediate(r)); };
const __asked = [];
let __answer = () => { throw new TypeError("Failed to fetch"); };
async function fetch(url, opts) {
  __asked.push({ url, method: (opts && opts.method) || "GET",
                 body: opts && opts.body ? JSON.parse(opts.body) : null });
  return __answer(url, opts);
}
const __json = (status, body, extra) => Object.assign(
  { ok: status < 400, status, redirected: false, json: async () => body }, extra || {});
let CAPS = {};
let JOBS = [];
let STATES = ["Evaluated", "Applied", "Rejected", "SKIP"];
let selectedJob = null;
let selectedNum = null;
let pending = 0;
// The report area: what interview prep puts there, as markup, is recorded,
// and the links a scenario puts in __anchors are what the markup holds.
const __anchors = [];
const els = { reportStatus: { value: "Evaluated" },
              reportBody: { _html: null, set innerHTML(v) { this._html = String(v); },
                            querySelectorAll: (sel) => (sel === 'a[href^="http"]' ? __anchors : []) } };
let __nextJobs = [];
let __reloads = 0;
async function loadJobs() { __reloads += 1; JOBS = __nextJobs; }
let __closed = 0;
function closeReportPane() { __closed += 1; resetKit(); }
function resetApplication() {}
let __action = null;
function showAction(text, kind) { __action = { text, kind }; }
const __writes = [];
let __writeOk = true;
async function changeStatus(job, status) {
  __writes.push(status);
  if (!__writeOk) return false;
  job.status_canonical = status;
  pending = 1;
  return true;
}
const __confirms = [];
let __confirmAnswer = true;
function confirm(text) { __confirms.push(text); return __confirmAnswer; }
async function askFeatures() { return false; }
const __copied = [];
const navigator = { clipboard: { writeText: async (t) => { __copied.push(t); } } };
let __now = 0;
Date.now = () => __now;
const __flat = (el) => [el, ...el.children.flatMap(__flat)];
const __buttonNamed = (label) => __flat(kitUi.panel).find(
  (n) => n.tagName === "button" && n.textContent === label);
const __dump = (el) => ({
  tag: el.tagName, cls: el.className, text: el.textContent, href: el.href, attrs: el.attrs,
  disabled: el.disabled, hidden: el.hidden, kids: el.children.map(__dump) });
const __job = (over) => Object.assign({ num: 7, report_num: "007", company: "Acme",
  role: "Analyst", posting_url: "https://www.linkedin.com/jobs/view/123", req_id: "",
  status_canonical: "Evaluated" }, over || {});
const __said = () => ({ msg: kitUi.msg.textContent, cls: kitUi.msg.className,
  progress: kitUi.progress.hidden ? null : kitUi.progress.textContent,
  watching: kitUi.watching, timers: __timers.length,
  asked: __asked.map((a) => a.method + " " + a.url) });
"""


def _kit_state(**over) -> str:
    """A kit as GET /api/kit/{num} answers it, as a JS expression."""
    from pipeline import apply_kit
    state = {
        "key": "0123456789abcdef", "built": True, "built_at": "2026-12-08T14:02:11",
        "company": "Acme", "role": "Analyst",
        "posting_url": "https://www.linkedin.com/jobs/view/123", "score": 4.4, "area": "",
        "facts": {"decision": "Apply", "pay": "$90,000-$110,000, stated in the posting",
                  "fits": ["Five years of reporting work."], "concern": "No SQL on record.",
                  "blocker": False},
        "employer": {}, "ask_first": "",
        "skip_decided": False, "easy_apply": False, "status": "Evaluated", "line": 4.0,
        "below_line": False, "tailor_anyway": False, "line_note": "",
        "resume": {"state": "tailored", "label": "Tailored résumé", "note": "",
                   "url": "/api/kit/file/0123456789abcdef/resume"},
        "cover": {"state": "ready", "text": "Dear team,\n\nI'd like to apply.", "note": "",
                  "url": "/api/kit/file/0123456789abcdef/cover"},
        "answers": [{"label": "Work authorization", "value": "US citizen"},
                    {"label": "", "value": "Open to relocation"}],
        "answers_note": "", "self_id_note": apply_kit.SELF_ID_LINE, "jd_source": "queue",
        "questions": {"state": "ready", "from": "form", "barred": "", "failed": False, "items": []},
        "jd_note": "", "report_num": "007", "building": None,
        "feature": {"available": True, "missing": [], "limits": [], "who": "you",
                    "message": "", "tailors": True},
    }
    state.update(over)
    return json.dumps(state)


def _kit(scenario: str) -> list:
    js = _js()
    funcs = "\n".join(_js_function(n, js) for n in _KIT_FUNCTIONS)
    program = (_KIT_DOM + funcs + "\n" + _js_block("const kitUi = {", js) + "\n"
               + _js_block("const KIT_DONE = {", js) + "\n"
               + _declarations(js, _KIT_DECLS))
    return _run_node(program, scenario)


# What the kit says when its Mark Applied was not saved.
_NOT_MARKED = ("Not marked Applied — nothing was saved. The message at the top of the page "
               "says why.")


def _kit_with_the_status_write(scenario: str) -> list:
    """The kit's harness with app.js's own changeStatus and loadJobs in place
    of the stubs, so a write the board never saw runs as the page runs it."""
    js = _js()
    stubs = _KIT_DOM
    for stub in ("async function loadJobs() { __reloads += 1; JOBS = __nextJobs; }\n",
                 stubs[stubs.index("async function changeStatus("):stubs.index("const __confirms")]):
        assert stub in stubs
        stubs = stubs.replace(stub, "")
    page = ("function render() {}\nfunction updatePushButton() {}\n"
            "function showSourceBanner() {}\nfunction populateStatusFilter() {}\n")
    funcs = "\n".join(_js_function(n, js) for n in (*_KIT_FUNCTIONS, "changeStatus", "loadJobs"))
    program = (stubs + page + funcs + "\n" + _js_block("const kitUi = {", js) + "\n"
               + _js_block("const KIT_DONE = {", js) + "\n"
               + _declarations(js, _KIT_DECLS))
    return _run_node(program, scenario)


def _walk(node: dict):
    yield node
    for kid in node["kids"]:
        yield from _walk(kid)


def _buttons(panel: dict) -> dict[str, dict]:
    return {n["text"]: n for n in _walk(panel) if n["tag"] == "button"}


class TestTheKitPanel:
    def test_model_text_is_set_as_text(self):
        """A letter (or an answer) carrying markup reaches the page as those
        characters, on a DOM whose innerHTML throws."""
        evil = "<img src=x onerror=alert(1)>Dear team"
        (panel,) = _kit(f"""
          kitUi.job = __job();
          renderKit(Object.assign({_kit_state()}, {{
            cover: {{state: "ready", text: {json.dumps(evil)}, note: "", url: null}},
            answers: [{{label: "<b>Pay</b>", value: "<i>90k</i>"}}]}}));
          __out.push(__dump(kitUi.panel));
        """)
        letter = next(n for n in _walk(panel) if n["cls"] == "kit-letter")
        assert letter["text"] == evil
        assert any(n["text"] == "<b>Pay</b>: <i>90k</i>Copy" for n in _walk(panel)
                   if n["cls"] == "kit-answer")

    def test_it_shows_what_the_kit_holds(self):
        (panel,) = _kit(f"""
          kitUi.job = __job();
          renderKit(Object.assign({_kit_state()}, {{area: "On-site Chicago, IL", easy_apply: true}}));
          __out.push(__dump(kitUi.panel));
        """)
        nodes = list(_walk(panel))
        warn = next(n for n in nodes if n["cls"] == "kit-warn")
        assert "On-site Chicago, IL" in warn["text"]
        posting = next(n for n in nodes if n["tag"] == "a" and n["text"] == "Open the posting ↗")
        assert posting["href"] == "https://www.linkedin.com/jobs/view/123"
        downloads = {n["href"]: n for n in nodes if n["cls"] == "kit-download"}
        assert set(downloads) == {"/api/kit/file/0123456789abcdef/resume",
                                  "/api/kit/file/0123456789abcdef/cover"}
        assert all("download" in n["attrs"] for n in downloads.values())
        assert any(n["text"] == "Easy Apply" for n in nodes)
        # Each answer has its Copy; the self-ID line comes last, with none.
        answers = next(n for n in nodes if n["tag"] == "section"
                       and n["kids"][0]["text"] == "Your standing answers")
        from pipeline import apply_kit
        assert [k["cls"] for k in answers["kids"][1:]] == ["kit-answer", "kit-answer", "kit-self-id"]
        assert answers["kids"][-1]["text"] == apply_kit.SELF_ID_LINE
        assert _buttons(panel)["✓ Mark Applied"]["disabled"] is False

    def test_what_helps_decide_comes_before_the_build(self):
        (panel,) = _kit(f"""
          kitUi.job = __job();
          renderKit(Object.assign({_kit_state()}, {{built: false,
            ask_first: "It looks like a recruiter's posting."}}));
          __out.push(__dump(kitUi.panel));
        """)
        text = panel["text"]
        parts = ["a recruiter's posting", "Analyst · Acme", "4.4", "$90,000-$110,000", "Five years",
                 "Biggest concern", "No SQL", "Build kit", "Where to apply"]
        assert [p for p in parts if p not in text] == []
        assert [text.index(p) for p in parts] == sorted(text.index(p) for p in parts)

    def test_a_kit_with_no_facts_shows_no_empty_headings(self):
        """An older server's kit, or a role whose report is not here."""
        (none, blank) = _kit(f"""
          kitUi.job = __job();
          for (const facts of [undefined, {{decision: "", pay: "", fits: [], concern: ""}}]) {{
            renderKit(Object.assign({_kit_state()}, {{facts, employer: undefined}}));
            __out.push(__dump(kitUi.panel));
          }}
        """)
        for panel in (none, blank):
            assert not any(n["cls"] == "kit-fact" for n in _walk(panel))
            assert "Open the posting ↗" in panel["text"]

    def test_the_employers_own_site_comes_first(self):
        found, closed, bad = _kit(f"""
          kitUi.job = __job();
          for (const employer of [{{url: "https://careers.acme.example/1"}},
                                  {{url: "", closed: true, checked: "2026-12-02"}},
                                  {{url: "javascript:alert(1)"}}]) {{
            renderKit(Object.assign({_kit_state()}, {{employer}}));
            __out.push(__dump(kitUi.panel));
          }}
        """)
        def links(panel):
            return [(n["href"], n["cls"]) for n in _walk(panel) if n["tag"] == "a" and n["cls"] != "kit-download"]
        posting = "https://www.linkedin.com/jobs/view/123"
        assert links(found) == [("https://careers.acme.example/1", "kit-go"), (posting, "")]
        assert links(closed) == links(bad) == [(posting, "kit-go")]
        assert "said this job is closed on 2026-12-02" in closed["text"]

    _ITEMS = [
        {"id": "a", "label": "Why Acme?", "hint": "", "kind": "long", "options": [], "required": True,
         "answer": "I like it <b>here</b>.", "basis": "Cut churn by 30%", "note": "", "status": "draft"},
        {"id": "b", "label": "Which have you used?", "hint": "", "kind": "choices", "options": ["SQL", "Excel", "R"],
         "required": False, "answer": "SQL\nR", "basis": "", "note": "", "status": "approved"},
        {"id": "c", "label": "Start date", "hint": "", "kind": "text", "options": [], "required": True,
         "answer": "", "basis": "", "note": "Not in your profile.", "status": "blank"},
        {"id": "d", "label": "Email", "hint": "", "kind": "text", "options": [], "required": True,
         "answer": "pat@example.com", "basis": "", "note": "", "status": "profile"},
        {"id": "e", "label": "Pronouns", "hint": "", "kind": "choice", "options": ["x"], "required": False,
         "answer": "", "basis": "", "note": "Yours to answer.", "status": "yours"}]

    def _questions(self, script, **over):
        """The questions section after `script`, which has `box(n)`, one question's box."""
        q = {"state": "ready", "from": "form", "barred": "", "failed": False, "items": self._ITEMS, **over}
        return _kit(f"""
          kitUi.job = __job();
          renderKit(Object.assign({_kit_state(questions=q)}));
          const box = (n) => __flat(kitUi.panel).filter((e) => e.className === "kit-question")[n];
          const press = (el, label) => __flat(el).find((n) => n.tagName === "button" && n.textContent === label).click();
          const buttons = (el) => __flat(el).filter((n) => n.tagName === "button").map((n) => n.textContent);
          {script}
        """)

    def test_each_question_offers_what_can_be_done_with_it(self):
        offered, text = self._questions("""
          __out.push([0, 1, 2, 3, 4].map((n) => buttons(box(n))), kitUi.panel.textContent);""")
        assert offered == [["Copy", "✓ Approve", "✎ Edit"], ["Copy", "✎ Edit"], ["✎ Write an answer"], ["Copy"], []]
        assert "Questions on the form" in text and "Why Acme? *Not approved" in text
        assert "From your profile: “Cut churn by 30%”" in text and "Yours to answer." in text

    def test_guesses_say_so_and_a_form_that_bars_ai_warns(self):
        guess, barred, none = [self._questions("__out.push(kitUi.panel.textContent);", **over)[0] for over in (
            {"from": "likely"}, {"barred": "Please do not use AI.", "items": []}, {"items": []})]
        assert "Questions it may ask" in guess and "guesses from the posting" in guess
        assert "asks applicants not to use AI: “Please do not use AI.”" in barred
        assert "Questions" not in none

    def test_approve_saves_the_draft_as_it_stands(self):
        saved = dict(self._ITEMS[0], status="approved", basis="", note="Used whenever a form asks this.")
        answer = {"state": "ready", "from": "form", "items": [saved]}
        sent, shown, kept = self._questions(f"""
          __answer = () => __json(200, {json.dumps(answer)});
          await press(box(0), "✓ Approve");
          __out.push(__asked[0], __dump(box(0)), kitUi.state.questions.items.length);""")
        assert sent == {"url": "/api/kit/answer", "method": "POST", "body": {
            "num": "7", "company": "Acme", "role": "Analyst", "url": "https://www.linkedin.com/jobs/view/123", "req": "",
            "id": "a", "question": "Why Acme?", "answer": "I like it <b>here</b>."}}
        assert set(sent["body"]) == set(server.KitAnswerRequest.model_fields)
        assert "✓ Approved" in shown["text"] and "Not approved" not in shown["text"] and kept == 1

    def test_edit_text_tick_choices_and_forget(self):
        empty, typed, ticked, forgot, cancelled = self._questions("""
          __answer = () => __json(500, {detail: "no"});
          const body = () => __asked[__asked.length - 1].body.answer;
          await press(box(2), "✎ Write an answer");
          await press(box(2), "Save as approved");               // nothing typed, nothing sent
          __out.push([__asked.length, box(2).said.textContent]);
          __flat(box(2)).find((n) => n.tagName === "textarea").value = "In two weeks";
          await press(box(2), "Save as approved");
          __out.push([__asked.length, body(), box(2).textContent.includes("Not saved.")]);
          await press(box(1), "✎ Edit");
          const ticks = __flat(box(1)).filter((n) => n.type === "checkbox");
          const before = ticks.map((t) => t.checked);
          ticks[1].checked = true;
          await press(box(1), "Save as approved");
          __out.push([before, body()]);
          await press(box(1), "Forget it");
          __out.push(body());
          await press(box(1), "Cancel");
          __out.push(buttons(box(1)));""")
        assert empty == [0, "Write an answer first."] and typed == [1, "In two weeks", True]
        assert ticked == [[True, False, True], "SQL\nExcel\nR"]
        assert forgot == "" and cancelled == ["Copy", "✎ Edit"]

    def test_missing_answers_are_a_part_to_build(self):
        labels = [self._questions("__out.push(kitUi.buttons[0].textContent);", state=s)[0]
                  for s in ("ready", "none", "stale")]
        assert labels == ["↻ Build again", "↻ Build what's missing", "↻ Bring it up to date"]

    def test_a_link_that_is_not_a_web_address_is_not_offered(self):
        (panel,) = _kit(f"""
          kitUi.job = __job();
          renderKit(Object.assign({_kit_state()}, {{posting_url: "javascript:alert(1)",
            resume: {{state: "untailored", label: "Your résumé (not tailored)", note: "",
                      url: "https://elsewhere.example/r.pdf"}}}}));
          __out.push(__dump(kitUi.panel));
        """)
        nodes = list(_walk(panel))
        assert not any("javascript" in (n["href"] or "") for n in nodes)
        assert not any(n["cls"] == "kit-download" and "elsewhere" in n["href"] for n in nodes)
        assert any("isn't a web address" in n["text"] for n in nodes if n["cls"] == "hint")

    def test_build_and_tailor_anyway_follow_the_line(self):
        """Not built: Build kit. Built: Build again. A held-back role (below
        the line, or Skip) has Tailor anyway and no Build again until the
        person has asked anyway, since a forced build would make nothing."""
        fresh, built, held, asked = _kit(f"""
          kitUi.job = __job();
          for (const over of [{{built: false}}, {{}},
              {{below_line: true, tailor_anyway: true, line_note: "below the line",
                resume: {{state: "untailored", label: "x", note: "", url: null}},
                cover: {{state: "none", text: "", note: "", url: null}}}},
              {{skip_decided: true}}]) {{
            renderKit(Object.assign({_kit_state()}, over));
            __out.push(kitUi.buttons.map((b) => b.textContent));
          }}
        """)
        assert fresh[0] == "Build kit"
        assert built[0] == "↻ Build again"
        assert "Tailor anyway" in held and "↻ Build again" not in held
        assert "↻ Build again" in asked and "Tailor anyway" not in asked

    def test_what_each_build_asks_for(self):
        """Build kit: what is missing. Build again: everything afresh, after a
        confirm, and on a role the person has tailored anyway, anyway again.
        Tailor anyway: after its confirm, unlocks both. A declined confirm
        sends nothing."""
        seen = _kit(f"""
          __answer = (url) => url.startsWith("/api/kit/build") ? __json(200, {{task_id: "t1"}})
                                                               : __json(200, {{status: "pending", steps: []}});
          const job = __job();
          for (const [over, label, answer] of [
              [{{built: false}}, "Build kit", true],
              [{{}}, "↻ Build again", false],
              [{{}}, "↻ Build again", true],
              [{{skip_decided: true}}, "↻ Build again", true],
              [{{below_line: true, tailor_anyway: true,
                 resume: {{state: "untailored", label: "x", note: "", url: null}},
                 cover: {{state: "none", text: "", note: "", url: null}}}}, "Tailor anyway", true]]) {{
            resetKit();
            kitUi.job = job;
            renderKit(Object.assign({_kit_state()}, over));
            __confirmAnswer = answer;
            __asked.length = 0;
            __confirms.length = 0;
            await __buttonNamed(label).click();
            const post = __asked.find((a) => a.method === "POST");
            __out.push({{body: post ? post.body : null, confirmed: __confirms.length}});
          }}
        """)
        build, declined, again, again_held, anyway = seen
        identity = {"num": "7", "company": "Acme", "role": "Analyst",
                    "url": "https://www.linkedin.com/jobs/view/123", "req": ""}
        assert build == {"body": {**identity, "force_resume": False, "force_cover": False,
                                  "tailor_below_line": False}, "confirmed": 0}
        assert declined == {"body": None, "confirmed": 1}
        assert again["body"]["force_resume"] and again["body"]["force_cover"]
        assert not again["body"]["tailor_below_line"]
        assert again_held["body"]["tailor_below_line"] is True
        assert anyway["confirmed"] == 1
        assert anyway["body"]["tailor_below_line"] is True and not anyway["body"]["force_resume"]

    def test_a_kit_missing_a_part_builds_only_that_part(self):
        """The kit's notes say "build the kit again" when one part failed or
        went out of date. The only button then was Build again, which forced
        both: retrying a failed letter re-bought the résumé, and fixing a
        stale résumé replaced a letter the person may already have copied. A
        build without force makes exactly what is missing or stale."""
        seen = _kit(f"""
          __answer = (url) => url.startsWith("/api/kit/build") ? __json(200, {{task_id: "t1"}})
                                                               : __json(200, {{status: "pending", steps: []}});
          const job = __job();
          const none = {{state: "none", text: "", note: "The AI couldn't write the cover letter this time.", url: null}};
          const failed = {{state: "untailored", label: "Your résumé (not tailored)",
                           note: "The AI couldn't tailor your résumé this time.", url: "/api/kit/file/0123456789abcdef/base-resume"}};
          for (const over of [
              {{cover: none}},
              {{resume: failed}},
              {{resume: Object.assign({{}}, failed, {{state: "stale", label: "Tailored résumé"}})}},
              {{cover: Object.assign({{}}, none, {{state: "stale", text: "Dear team"}})}},
              // A local copy that has since installed LibreOffice: the résumé
              // the last build could not make is now missing.
              {{resume: failed, feature: {{available: true, tailors: true, missing: []}}}},
              // A server that still can't make a PDF: no shortfall a build fixes.
              {{resume: failed, feature: {{available: true, tailors: false, missing: []}}}},
              // A held-back role tailored anyway, its letter out of date.
              {{below_line: true, cover: Object.assign({{}}, none, {{state: "stale", text: "Dear team"}})}}]) {{
            resetKit();
            kitUi.job = job;
            renderKit(Object.assign({_kit_state()}, over));
            const labels = kitUi.buttons.map((b) => b.textContent);
            __asked.length = 0;
            __confirms.length = 0;
            await kitUi.buttons[0].click();
            const post = __asked.find((a) => a.method === "POST");
            __out.push({{labels, body: post ? post.body : null, confirmed: __confirms.length,
                         hints: __flat(kitUi.panel).filter((n) => n.className === "hint").map((n) => n.textContent)}});
          }}
        """)
        cover_failed, resume_failed, resume_stale, cover_stale, installed, no_pdf, held = seen
        finish = {"force_resume": False, "force_cover": False}
        for case, label in [(cover_failed, "↻ Build what's missing"),
                            (resume_failed, "↻ Build what's missing"),
                            (resume_stale, "↻ Bring it up to date"),
                            (cover_stale, "↻ Bring it up to date"),
                            (installed, "↻ Build what's missing")]:
            assert case["labels"] == [label], case
            assert {k: case["body"][k] for k in finish} == finish, case
            assert case["body"]["tailor_below_line"] is False and case["confirmed"] == 0
            assert any("only the parts the kit is missing or has out of date" in h
                       for h in case["hints"]), case
        assert no_pdf["labels"] == ["↻ Build again"] and no_pdf["body"]["force_cover"] is True
        assert held["labels"] == ["↻ Bring it up to date"]
        assert held["body"]["tailor_below_line"] is True and not held["body"]["force_cover"]

    def test_a_blocked_kit_says_why_and_builds_nothing(self):
        (panel,) = _kit(f"""
          kitUi.job = __job();
          renderKit(Object.assign({_kit_state()}, {{built: false, feature: {{available: false,
            who: "you", message: "Your profile isn't on this board yet.", missing: []}}}}));
          __out.push(__dump(kitUi.panel));
        """)
        assert _buttons(panel)["Build kit"]["disabled"] is True
        blocked = next(n for n in _walk(panel) if n["cls"] == "kit-blocked")
        assert blocked["text"] == "Your profile isn't on this board yet.→ ⚙ Setup"

    def test_a_blocked_kit_turns_off_only_the_builds_that_spend(self):
        """The server refuses only a build that would spend (would_spend), so
        the page does too: a held-back role's first build gathers its own
        résumé and answers with no key, while Tailor anyway and every build of
        a role over the line need one."""
        blocked = '{available: false, who: "you", message: "No key.", missing: []}'
        held, over, built = _kit(f"""
          kitUi.job = __job();
          const no = {{state: "none", text: "", note: "", url: null}};
          for (const over of [
              {{built: false, below_line: true, tailor_anyway: true, cover: no,
                resume: {{state: "untailored", label: "x", note: "", url: null}}}},
              {{built: false}},
              {{}}]) {{
            renderKit(Object.assign({_kit_state()}, over, {{feature: {blocked}}}));
            __out.push({{buttons: Object.fromEntries(kitUi.buttons.map((b) => [b.textContent, b.disabled])),
                         hints: __flat(kitUi.panel).filter((n) => n.className === "hint").map((n) => n.textContent),
                         blocked: __flat(kitUi.panel).filter((n) => n.className === "kit-blocked").map((n) => n.textContent)}});
          }}
        """)
        assert held["buttons"] == {"Build kit": False, "Tailor anyway": True}
        assert any("doesn't use your AI key" in h for h in held["hints"])
        assert held["blocked"] and held["blocked"][0].startswith("No key.")
        assert over["buttons"] == {"Build kit": True} and over["blocked"]
        assert not any("uses your AI key" in h for h in over["hints"])
        assert built["buttons"] == {"↻ Build again": True}
        # A watch still turns every button off, the free one included.
        (busy,) = _kit(f"""
          kitUi.job = __job();
          renderKit(Object.assign({_kit_state()}, {{built: false, below_line: true,
            tailor_anyway: true, feature: {blocked}}}));
          kitUi.watching = "t1";
          applyKitButtons();
          __out.push(kitUi.buttons.map((b) => b.disabled));
        """)
        assert busy == [True, True]

    def test_a_server_that_cant_make_pdfs_says_so_before_a_build(self):
        (panel,) = _kit(f"""
          kitUi.job = __job();
          renderKit(Object.assign({_kit_state()}, {{built: false, feature: {{available: true,
            tailors: false, missing: [{{code: "resume_pdf", who: "admin", blocks: false,
            message: "This server can't make résumé PDFs yet."}}]}}}}));
          __out.push(__dump(kitUi.panel));
        """)
        hints = [n["text"] for n in _walk(panel) if n["cls"] == "hint"]
        assert "This server can't make résumé PDFs yet." in hints
        assert any(h.startswith("Building writes a cover letter") for h in hints)

    def test_copy_copies_the_letter_and_each_answer(self):
        """What lands in the form is what the person copies: the letter's own
        text, never its note, and each answer's value, never its label."""
        (seen,) = _kit(f"""
          kitUi.job = __job();
          renderKit(Object.assign({_kit_state()}, {{
            cover: {{state: "stale", text: "Dear team,\\n\\nI'd like to apply.",
                     note: "Written before this role was last evaluated.", url: null}}}}));
          for (const label of ["Copy letter", "Copy"]) await __buttonNamed(label).click();
          const copies = __flat(kitUi.panel).filter((n) => n.tagName === "button"
                                                     && n.textContent === "Copy");
          await copies[copies.length - 1].click();
          __out.push(__copied.slice());
        """)
        assert seen == ["Dear team,\n\nI'd like to apply.", "US citizen", "Open to relocation"]

    def test_every_build_button_is_off_while_a_build_is_asked_for_or_watched(self):
        """And a click that lands anyway sends nothing: one build at a time
        from a panel, whatever the button's state."""
        (seen,) = _kit(f"""
          __answer = () => __json(200, {{status: "pending", steps: []}});
          kitUi.job = __job();
          renderKit(Object.assign({_kit_state()}, {{below_line: true, tailor_anyway: true,
            cover: {{state: "none", text: "", note: "", url: null}}}}));
          const states = [];
          for (const [watching, starting] of [["t1", false], [null, true], [null, false]]) {{
            kitUi.watching = watching;
            kitUi.starting = starting;
            applyKitButtons();
            states.push(kitUi.buttons.map((b) => b.disabled));
          }}
          kitUi.watching = "t1";
          __asked.length = 0;
          for (const b of kitUi.buttons) await b.click();
          __out.push({{states, labels: kitUi.buttons.map((b) => b.textContent),
                       posts: __asked.filter((a) => a.method === "POST").length}});
        """)
        assert len(seen["labels"]) == 2
        assert seen["states"] == [[True, True], [True, True], [False, False]]
        assert seen["posts"] == 0

    def test_mark_applied_is_the_status_write(self):
        marked, refused = _kit(f"""
          const job = __job();
          selectedJob = job;
          kitUi.job = job;
          kitUi.state = {_kit_state()};
          await finishKit(job, "Applied");
          const button = () => __flat(kitUi.panel).find((n) => n.tagName === "button"
                                                         && n.textContent.includes("Applied"));
          __out.push({{writes: __writes.slice(), picker: els.reportStatus.value,
                       button: button().textContent, disabled: button().disabled,
                       msg: kitUi.msg.textContent}});
          __writeOk = false;
          const other = __job({{num: 8}});
          selectedJob = other;
          kitUi.job = other;
          showKitMessage("", "");
          await finishKit(other, "Applied");
          __out.push({{msg: kitUi.msg.textContent, status: other.status_canonical}});
        """)
        assert marked["writes"] == ["Applied"] and marked["picker"] == "Applied"
        assert marked["button"] == "Marked Applied ✓" and marked["disabled"] is True
        assert "Push" in marked["msg"]
        assert refused == {"msg": _NOT_MARKED, "status": "Evaluated"}

    def test_skip_and_undo_are_status_writes_too(self):
        """Skip beside Mark Applied; Undo, for a wrong tap, puts back what the
        row was before either, and only until it has."""
        seen = _kit(f"""
          const job = __job();
          selectedJob = job;
          kitUi.job = job;
          kitUi.state = {_kit_state()};
          renderKit(kitUi.state);
          const labels = () => __flat(__flat(kitUi.panel).find((n) => n.className.includes("kit-finish")))
            .filter((n) => n.tagName === "button").map((n) => n.textContent);
          __out.push(labels());
          for (const label of ["✕ Skip this role", "✓ Mark Applied", "↶ Undo"]) {{
            await __buttonNamed(label).click();
            __out.push([labels(), els.reportStatus.value, kitUi.msg.textContent.split(".")[0]]);
          }}
          __out.push(__writes);
        """)
        start, skipped, applied, undone, writes = seen
        assert start == ["✓ Mark Applied", "✕ Skip this role"]
        assert skipped == [["✓ Mark Applied", "Skipped ✓", "↶ Undo"], "SKIP", "Skipped"]
        assert applied == [["Marked Applied ✓", "✕ Skip this role", "↶ Undo"], "Applied", "Marked Applied"]
        assert undone == [start, "Evaluated", "Put back to Evaluated"]
        assert writes == ["SKIP", "Applied", "Evaluated"]

    def test_a_write_that_never_reached_the_board_marks_nothing(self):
        """The real status write, offline: its resync cannot reach the board
        either, and used to throw out of it with the row left showing
        Applied — nothing saved, the browser's "Failed to fetch" the only
        word. The row goes back, the page says it in words, nothing throws."""
        hosted, local = _kit_with_the_status_write(f"""
          for (const kind of ["owner", ""]) {{
            CAPS = kind ? {{mode: {{kind}}}} : {{}};
            const job = __job({{status: "Evaluated"}});
            JOBS = [job];
            selectedJob = job;
            els.reportStatus.value = "Evaluated";
            kitUi.job = job;
            kitUi.state = {_kit_state()};
            renderKit(kitUi.state);
            showKitMessage("", "");
            await finishKit(job, "Applied");
            __out.push({{status: job.status_canonical, shown: job.status,
                         pending: job.pending || false, action: __action,
                         picker: els.reportStatus.value, msg: kitUi.msg.textContent,
                         button: __buttonNamed("✓ Mark Applied") ? "open" : "gone",
                         asked: __asked.map((a) => a.method + " " + a.url)}});
            __asked.length = 0;
          }}
        """)
        assert hosted["action"] == {"text": _UNREACHABLE, "kind": "error"}
        assert local["action"] == {"text": "Failed to fetch", "kind": "error"}
        for seen in (hosted, local):
            assert seen["status"] == "Evaluated" and seen["shown"] == "Evaluated"
            assert seen["pending"] is False and seen["picker"] == "Evaluated"
            assert seen["msg"] == _NOT_MARKED and seen["button"] == "open"
            assert seen["asked"] == ["POST /api/status", "GET /api/jobs"]

    def test_a_sign_in_page_is_not_a_saved_status(self):
        (seen,) = _kit_with_the_status_write(f"""
          CAPS = {{mode: {{kind: "owner"}}}};
          const job = __job();
          JOBS = [job];
          kitUi.job = job;
          kitUi.state = {_kit_state()};
          __answer = () => __json(200, {{}}, {{redirected: true,
            json: async () => {{ throw new SyntaxError("Unexpected token '<'"); }}}});
          await finishKit(job, "Applied");
          __out.push({{status: job.status_canonical, action: __action,
                       msg: kitUi.msg.textContent}});
        """)
        assert seen["status"] == "Evaluated"
        assert seen["action"] == {"text": "You may have been signed out — reload this page.",
                                  "kind": "error"}
        assert seen["msg"] == _NOT_MARKED


class TestTheKitButton:
    def test_it_toggles_but_reopens_a_panel_showing_no_kit(self):
        """A 409 leaves the panel open with only "…open the kit again"; the
        click that sentence asks for used to close it instead."""
        opened, closed = _kit(f"""
          __answer = () => __json(200, {_kit_state()});
          selectedJob = __job();
          kitUi.panel.hidden = false;           // the refusal's sentence, no kit
          kitUi.state = null;
          toggleKit();
          await __settle();
          __out.push({{hidden: kitUi.panel.hidden, shown: Boolean(kitUi.state),
                       asked: __asked.map((a) => a.method + " " + a.url.split("?")[0])}});
          toggleKit();                          // a kit on show: the click puts it away
          __out.push({{hidden: kitUi.panel.hidden, shown: Boolean(kitUi.state)}});
        """)
        assert opened == {"hidden": False, "shown": True, "asked": ["GET /api/kit/7"]}
        assert closed == {"hidden": True, "shown": False}

    def test_the_page_wires_the_kit_in(self):
        """The handler is the toggle above; another report, or the pane put
        away, puts the kit away with it (its Mark Applied names the row it was
        opened for); and capabilities set the button."""
        js = _js()
        assert 'kitUi.btn.addEventListener("click", toggleKit);' in js
        for fn in ("openReport", "closeReportPane"):
            assert "resetKit();" in _js_function(fn, js), fn
        assert "applyKitFeature();" in _js_function("loadCaps", js)
        # A blocked kit is asked about again on each report: by the feature,
        # since the button is no longer disabled to say so.
        assert "if (kitBlocked(kitFeature())) refreshKitFeature();" in _js_function("openReport", js)
        assert "kitUi.btn.disabled)" not in js, "readiness is the feature's, not the button's"

    def _apply(self, caps: str) -> dict:
        (seen,) = _kit(f"""
          CAPS = {caps};
          applyKitFeature();
          const b = kitUi.btn, u = kitUi.unavailable;
          __out.push({{hidden: b.hidden, disabled: b.disabled, title: b.title,
                       note_hidden: u.hidden, note: u.textContent, links: u.children.length}});
        """)
        return seen

    def test_a_blocked_kit_keeps_it_and_says_why(self):
        """A gap blocks building, not reading: a kit already built, its résumé,
        letter and answers, must still open — and the build that spends
        nothing still runs. It used to disable the button outright."""
        yours = self._apply('{features: {kit: {available: false, who: "you", '
                            'message: "Add an AI key in ⚙ Setup."}}}')
        assert not yours["disabled"] and not yours["hidden"] and yours["title"] == "the kit"
        assert not yours["note_hidden"] and yours["note"].startswith("📋 Apply kit: Add an AI key")
        assert yours["links"] == 2, "the person's own gap gets Setup's link"
        admin = self._apply('{features: {kit: {available: false, who: "admin", '
                            'message: "Ask whoever runs this server."}}}')
        assert not admin["disabled"] and admin["links"] == 1

    def test_a_blocked_kit_still_opens_and_reads_the_kit(self):
        disabled, seen = _kit(f"""
          CAPS = {{features: {{kit: {{available: false, who: "you", message: "No key."}}}}}};
          applyKitFeature();
          __answer = () => __json(200, Object.assign({_kit_state()}, {{
            feature: CAPS.features.kit}}));
          selectedJob = __job();
          __out.push(kitUi.btn.disabled);
          toggleKit();                          // what the button's click runs
          await __settle();
          __out.push({{hidden: kitUi.panel.hidden, asked: __asked.map((a) => a.method + " " + a.url.split("?")[0]),
                       downloads: __flat(kitUi.panel).filter((n) => n.className === "kit-download").length,
                       letter: __flat(kitUi.panel).some((n) => n.className === "kit-letter")}});
        """)
        assert disabled is False
        assert seen == {"hidden": False, "asked": ["GET /api/kit/7"], "downloads": 2,
                        "letter": True}

    def test_a_ready_kit_and_an_unknown_server_leave_it_alone(self):
        for caps in ('{features: {kit: {available: true}}}', "{}"):
            seen = self._apply(caps)
            assert not seen["hidden"] and not seen["disabled"] and seen["note_hidden"]
            assert seen["title"] == "the kit"

    def test_a_server_with_no_kit_hides_it(self):
        """Features that name no kit come from a server with no kit routes (a
        page reloaded after ⬆ Update, before the restart)."""
        seen = self._apply("{features: {add_job: {available: true}}}")
        assert seen["hidden"] and seen["note_hidden"]


class TestTheKitWatch:
    """The page polls /api/tasks/{id} while a kit builds: the step names and
    the time, until it ends, and a plain sentence for every way the watch
    itself can end."""

    def test_it_shows_the_steps_and_the_time(self):
        (seen,) = _kit("""
          kitUi.job = __job();
          __answer = () => __json(200, {status: "pending", elapsed: 65,
            steps: ["Reading your profile", "Getting your résumé ready"]});
          watchKitBuild(kitUi.job, "t1", kitUi.view);
          await __settle();
          __out.push(__said());
        """)
        assert seen["progress"] == ("✓ Reading your profile⏳ Getting your résumé ready…"
                                    "Building for 1 min 05 s — a kit usually takes a minute or two.")
        assert seen["watching"] == "t1" and seen["timers"] == 1
        assert seen["asked"] == ["GET /api/tasks/t1"]

    def test_a_finished_build_reads_the_kit_again(self):
        ready, noted, held = _kit(f"""
          kitUi.job = __job();
          let __result = {{resume: "tailored", cover: "ready", notes: []}};
          __answer = (url) => url.startsWith("/api/tasks/")
            ? __json(200, {{status: "done", steps: [], elapsed: 70, result: __result}})
            : __json(200, Object.assign({_kit_state()}, {{
                cover: {{state: "none", text: "", note: "The AI couldn't write it.", url: null}}}}));
          watchKitBuild(kitUi.job, "t1", kitUi.view);
          await __settle();
          __out.push(__said());
          __result = {{resume: "tailored", cover: "none",
                      notes: ["The AI couldn't write it.", "Something else."]}};
          watchKitBuild(kitUi.job, "t2", kitUi.view);
          await __settle();
          __out.push(__said());
          // A held-back role's build says the line's note: the kit asked for.
          __answer = (url) => url.startsWith("/api/tasks/")
            ? __json(200, {{status: "done", steps: [], elapsed: 2,
                           result: {{resume: "untailored", cover: "none", notes: ["below the line"]}}}})
            : __json(200, Object.assign({_kit_state()}, {{line_note: "below the line"}}));
          watchKitBuild(kitUi.job, "t3", kitUi.view);
          await __settle();
          __out.push(__said());
        """)
        assert ready["msg"] == "The kit is ready." and "ok" in ready["cls"]
        assert held["msg"] == "The kit is ready." and "ok" in held["cls"]
        assert ready["asked"][-1].startswith("GET /api/kit/7?company=Acme&role=Analyst")
        assert ready["progress"] is None and ready["watching"] is None
        assert noted["msg"] == "The kit is built, but: Something else." and "warn" in noted["cls"]

    def test_a_description_note_alone_is_a_kit_ready(self):
        """A hosted board reads no Indeed description, so most of its kits are
        written from the evaluation: that is said below the letter, and the
        build still made what it was asked for."""
        (seen,) = _kit(f"""
          kitUi.job = __job();
          const note = "No job description could be read for this role, so the résumé and the cover letter were written from its evaluation alone.";
          __answer = (url) => url.startsWith("/api/tasks/")
            ? __json(200, {{status: "done", steps: [], elapsed: 9,
                           result: {{built: true, resume: "tailored", cover: "ready", notes: [note]}}}})
            : __json(200, Object.assign({_kit_state()}, {{jd_source: "report", jd_note: note}}));
          watchKitBuild(kitUi.job, "t1", kitUi.view);
          await __settle();
          __out.push(Object.assign(__said(), {{hints: __flat(kitUi.panel).filter(
            (n) => n.className === "hint").map((n) => n.textContent)}}));
        """)
        assert seen["msg"] == "The kit is ready." and "ok" in seen["cls"]
        assert any(h.startswith("No job description could be read") for h in seen["hints"])

    def test_a_build_that_stopped_at_the_profile_says_why_and_no_more(self):
        (seen,) = _kit(f"""
          kitUi.job = __job();
          __answer = (url) => url.startsWith("/api/tasks/")
            ? __json(200, {{status: "done", steps: ["Reading your profile"], elapsed: 1,
                           result: {{built: false, resume: "none", cover: "none",
                                     notes: ["Your profile isn't on this board yet. Finish ⚙ Setup to add it."]}}}})
            : __json(200, Object.assign({_kit_state()}, {{built: false}}));
          watchKitBuild(kitUi.job, "t1", kitUi.view);
          await __settle();
          __out.push(__said());
        """)
        assert seen["msg"] == "Your profile isn't on this board yet. Finish ⚙ Setup to add it."
        assert "warn" in seen["cls"]

    def test_a_failed_build_says_why_and_shows_what_it_made(self):
        (seen,) = _kit(f"""
          kitUi.job = __job();
          __answer = (url) => url.startsWith("/api/tasks/")
            ? __json(200, {{status: "error", steps: [], elapsed: 9,
                           error: "Something went wrong while building the kit."}})
            : __json(200, {_kit_state()});
          watchKitBuild(kitUi.job, "t1", kitUi.view);
          await __settle();
          __out.push(__said());
        """)
        assert seen["msg"] == "Something went wrong while building the kit."
        assert "error" in seen["cls"] and seen["asked"][-1].startswith("GET /api/kit/7?")

    @pytest.mark.parametrize("kind, said", [
        ("owner", "You may have been signed out — reload this page. Your kit keeps building"),
        ("local", "Lost contact with the server — check that it's still running"),
    ])
    def test_polls_that_get_no_answer_stop_and_say_why(self, kind, said):
        (seen,) = _kit(f"""
          CAPS = {{mode: {{kind: "{kind}"}}}};
          kitUi.job = __job();
          watchKitBuild(kitUi.job, "t1", kitUi.view);
          await __settle();
          await __drain(10);
          __out.push(__said());
        """)
        assert seen["msg"].startswith(said) and "warn" in seen["cls"]
        assert len(seen["asked"]) == 4 and seen["timers"] == 0 and seen["watching"] is None

    def test_an_unknown_task_is_lost_track_and_a_redirect_is_signed_out(self):
        lost, redirected = _kit("""
          kitUi.job = __job();
          __answer = () => __json(404, {detail: "Unknown task"});
          watchKitBuild(kitUi.job, "t1", kitUi.view);
          await __settle();
          __out.push(__said());
          __asked.length = 0;
          __answer = () => __json(200, {}, {redirected: true});
          watchKitBuild(kitUi.job, "t2", kitUi.view);
          await __settle();
          __out.push(__said());
        """)
        assert lost["msg"].startswith("Lost track of this build") and lost["timers"] == 0
        assert redirected["msg"].startswith("You may have been signed out")
        assert redirected["asked"] == ["GET /api/tasks/t2"]

    def test_a_gateway_answer_keeps_watching_and_the_deadline_stops_it(self):
        (going, stopped) = _kit("""
          kitUi.job = __job();
          __answer = () => __json(502, {});
          watchKitBuild(kitUi.job, "t1", kitUi.view);
          await __settle();
          await __drain(5);
          __out.push(__said());
          __now = KIT_WATCH_MS;
          await __drain(1);
          __out.push(__said());
        """)
        assert going["timers"] == 1 and going["watching"] == "t1" and going["msg"] == ""
        assert stopped["msg"].startswith("This build is taking far longer than it should")
        assert stopped["timers"] == 0 and stopped["watching"] is None

    def test_a_panel_put_away_stops_its_watch(self):
        (seen,) = _kit("""
          kitUi.job = __job();
          __answer = () => __json(200, {status: "pending", steps: [], elapsed: 1});
          watchKitBuild(kitUi.job, "t1", kitUi.view);
          await __settle();
          resetKit();
          __asked.length = 0;
          await __drain(3);
          __out.push(__said());
        """)
        assert seen["asked"] == [] and seen["timers"] == 0

    def test_a_reloaded_page_finds_its_build_again(self):
        """The kit's GET names a build still running for it (`building`)."""
        (seen,) = _kit(f"""
          __answer = (url) => url.startsWith("/api/kit/")
            ? __json(200, Object.assign({_kit_state()}, {{building: "t9"}}))
            : __json(200, {{status: "pending", steps: ["Reading your profile"], elapsed: 3}});
          await openKit(__job());
          await __settle();
          __out.push(__said());
        """)
        assert seen["watching"] == "t9" and "GET /api/tasks/t9" in seen["asked"]
        assert seen["progress"].startswith("⏳ Reading your profile…")


class TestTheKitRefusals:
    def test_a_board_changed_under_the_tab_closes_a_row_that_is_gone(self):
        """409 with the row gone: the board is reloaded, as the sentence says,
        the pane closes, and the sentence moves to the header."""
        gone, kept = _kit(f"""
          const sentence = "The board changed since this page loaded — it has been reloaded; open the kit again.";
          __answer = () => __json(409, {{detail: sentence}});
          selectedJob = __job();
          await openKit(selectedJob);
          __out.push({{reloads: __reloads, closed: __closed, action: __action}});
          const busy = "An apply kit is still being built — try again when it finishes.";
          __nextJobs = [__job({{num: 9}})];
          selectedJob = __job();
          kitUi.job = selectedJob;
          kitUi.state = {_kit_state()};
          __answer = () => __json(409, {{detail: busy}});
          await startKitBuild({{}});
          __out.push({{closed: __closed, msg: kitUi.msg.textContent, num: selectedJob.num,
                       starting: kitUi.starting}});
        """)
        assert gone["reloads"] == 1 and gone["closed"] == 1
        assert gone["action"]["text"].startswith("The board changed") and gone["action"]["kind"] == "error"
        # Work already running: the same row, found again by what it is (it
        # took another number in the reload), keeps its pane.
        assert kept == {"closed": 1, "msg": "An apply kit is still being built — try again when it "
                                            "finishes.", "num": 9, "starting": False}

    def test_a_refusal_without_a_sentence_is_said_plainly(self):
        hosted, local = _kit("""
          for (const kind of ["owner", "local"]) {
            CAPS = {mode: {kind}};
            __out.push(kitRefusal({status: 502}, {}));
          }
        """)
        assert hosted.startswith("The board couldn't do that just now (error 502)")
        assert "ask whoever runs this server" in hosted
        assert local == "The server couldn't do that (error 502) — the terminal running the UI says why."

    def test_a_request_that_reaches_no_board_is_said_as_every_button_says_it(self):
        """A kit request that never got an answer is said in the board's one
        sentence for that (requestFailedText: UNREACHABLE hosted), a sign-in
        page in SIGNED_OUT, and on this machine in the kit's own words rather
        than the browser's "Failed to fetch"."""
        hosted, redirected, local = _kit("""
          CAPS = {mode: {kind: "owner"}};
          await openKit(__job());
          __out.push(kitUi.msg.textContent);
          __answer = () => __json(200, {}, {redirected: true});
          await openKit(__job());
          __out.push(kitUi.msg.textContent);
          CAPS = {};
          __answer = () => { throw new TypeError("Failed to fetch"); };
          await openKit(__job());
          __out.push(kitUi.msg.textContent);
        """)
        assert hosted == _UNREACHABLE
        assert redirected == "You may have been signed out — reload this page."
        assert local == ("Couldn't reach the server — check that it's still running, then "
                         "reload this page.")



# ── interview prep ───────────────────────────────────────────────────────────

class TestThePrepButtonIsTheOwners:
    """Interview prep sits beside the kit, outside #skill-actions (which every
    caller but the machine's loses), so a hosted board's owner keeps it."""

    def test_it_is_in_the_report_header_outside_skill_actions(self):
        page = _page()
        chain = {i for _, i in page.ancestors["prep-btn"]}
        assert "report-pane" in chain and "skill-actions" not in chain
        for companion in ("prep-bar", "prep-panel", "prep-notes"):
            around = {i for _, i in page.ancestors[companion]}
            assert "report-pane" in around, companion
            assert not around & {"skill-actions", "skill-panel", "kit-panel"}, companion

    def test_it_is_held_to_the_request_it_makes(self):
        assert server._CONTROL_ROUTES["prep-btn"] == ("POST", "/api/skills/start")
        start = _js_function("startPrep")
        assert 'kitFetch("/api/skills/start", {' in start and 'method: "POST"' in start

    def test_its_bar_and_form_go_with_it(self):
        pairs = dict(re.findall(r'"([\w-]+)":\s*\[([^\]]*)\]', _js_const("MODE_COMPANIONS")))
        assert set(re.findall(r'"([^"]+)"', pairs.get("prep-btn", ""))) == {"prep-bar",
                                                                            "prep-panel"}

    def test_the_paths_it_reads_are_routes(self):
        paths = {r.path for r in server.app.routes}
        assert {"/api/skills/prep/{num}", "/api/skills/prep/{num}/file", "/api/skills/start",
                "/api/tasks/{task_id}"} <= paths
        url = _js_function("prepUrl")
        assert "`/api/skills/prep/${encodeURIComponent(String(job.num))}${tail || \"\"}`" in url
        assert 'prepUrl(prepUi.job, "/file")' in _js_function("renderPrepBar")
        assert "watchTask(taskId, {" in _js_function("watchPrep")

    def test_only_the_servers_inert_prep_goes_in_as_markup(self):
        """The prep is the server's render of it (data.render_markdown_html, as
        a report is); everything else here — the dates, the notes, every
        sentence — is set as text."""
        code = re.sub(r"^\s*//.*$", "", _prep_js(), flags=re.M)
        assert re.findall(r".*innerHTML.*", code) == [
            "  els.reportBody.innerHTML = prepUi.state.html;"]

    def test_the_notes_box_holds_what_the_server_takes_and_says_so(self):
        from pipeline.app import skills
        assert _page().attrs["prep-notes"]["maxlength"] == str(skills.PREP_NOTES_MAX)
        html = (Path(server.__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
        label = re.search(r'<label for="prep-notes">(.*?)</label>', html, re.S).group(1)
        assert f"up to {skills.PREP_NOTES_MAX:,} characters" in label

    def test_the_form_says_where_the_notes_go(self):
        """An invite carries a join link, a passcode and names; the notes are
        sent to the AI provider, and the person is told before they paste."""
        hint = _js_const("PREP_HINT")
        assert "go to your AI provider" in hint
        assert "meeting links, passcodes and phone numbers" in hint

    def test_the_prep_s_hints_sit_flush(self):
        """`.hint` carries a bottom margin of its own; in the prep's bar it sits
        beside buttons in a centred row, so the prep resets it as the kit does."""
        css = (Path(server.__file__).parent / "static" / "styles.css").read_text(encoding="utf-8")
        rule = re.search(r"\.prep-bar \.hint, \.prep-panel \.hint \{([^}]*)\}", css).group(1)
        assert re.search(r"(^|;)\s*margin:\s*0\s*;", rule)

    def test_links_in_the_report_area_are_readable(self):
        """A prep's closing research list is all links, and the browser's own
        blue (rgb(0, 0, 238)) is close to unreadable on the dark report pane:
        #report-body's links take the accent colour, visited ones too, as the
        header's, the kit's and the prep bar's already did."""
        rules = {sel.strip(): body for prelude, body, _ in _css_blocks(_css())
                 if not prelude.startswith("@") for sel in prelude.split(",")}
        for sel in ("#report-body a", "#report-body a:visited"):
            assert sel in rules, f"styles.css has no {sel} rule"
            assert re.search(r"(^|;)\s*color:\s*var\(--accent\)", rules[sel]), sel

    def test_the_start_sends_every_field_the_server_reads_and_no_other(self):
        start = _js_function("startPrep")
        body = re.search(r"JSON\.stringify\((\{.*?\})\),\n", start, re.S).group(1)
        assert "...rowIdentity(job)" in body
        keys = set(_object_pairs(body.replace("...rowIdentity(job),", ""))) | set(
            _object_pairs(re.search(r"return (\{[^}]*\});", _js_function("rowIdentity")).group(1)))
        assert keys == set(server.SkillStartRequest.model_fields)

    def test_the_reads_take_the_identity_as_their_query(self):
        import inspect
        ident = set(_object_pairs(re.search(r"return (\{[^}]*\});",
                                            _js_function("rowIdentity")).group(1)))
        for route in (server.prep_view, server.prep_file):
            assert ident <= set(inspect.signature(route).parameters), route.__name__
        assert "new URLSearchParams(rowIdentity(job))" in _js_function("prepUrl")

    def test_the_watch_outlasts_what_the_server_allows_a_prep(self):
        """One AI call, given LLM_JOB_BUDGET by the server plus the request in
        flight (LLM_TIMEOUT). A shorter watch abandons a prep that finishes."""
        from pipeline import batch_evaluate
        ms = eval(_js_const("PREP_WATCH_MS").split("=", 1)[1].strip().rstrip(";"), {})  # noqa: S307
        assert ms / 1000 >= batch_evaluate._llm_job_budget() + batch_evaluate._llm_timeout()

    def test_the_page_wires_it_in(self):
        js = _js()
        assert 'prepUi.btn.addEventListener("click", togglePrep);' in js
        assert 'prepUi.start.addEventListener("click", startPrep);' in js
        assert 'prepUi.notes.addEventListener("input", notePrepNotesCap);' in js
        for fn in ("openReport", "closeReportPane"):
            assert "resetPrep();" in _js_function(fn, js), fn
        assert "loadPrepFor(job);" in _js_function("openReport", js)
        assert "applyPrepFeature();" in _js_function("loadCaps", js)
        # What a viewer may not use is hidden before the list is drawn, which goes by it.
        assert _js_function("loadCaps", js).index("applyMode();") < _js_function("loadCaps", js).index("render();")


_PREP_FUNCTIONS = (
    "prepFeature", "applyPrepFeature", "prepOffered", "prepUrl", "showPrepMessage", "resetPrep",
    "loadPrepFor", "loadPrep", "renderPrepBar", "showPrep", "showEvaluation", "renderPrepForm",
    "notePrepNotesCap", "togglePrep", "startPrep", "watchPrep", "linksOpenAside",
)
_PREP_DECLS = ("PREP_WATCH_MS", "PREP_AGAIN_CONFIRM", "PREP_OTHER_CONFIRM", "PREP_HINT",
               "PREP_NOTES_NOT_KEPT",
               "PREP_NOT_OURS", "PREP_NOT_OURS_HOSTED", "PREP_UNPLACED", "reportBodyShown")


def _prep_state(**over) -> str:
    """Interview prep as GET /api/skills/prep/{num} answers it, as a JS expression."""
    state = {"exists": True, "ours": True, "prepared_at": "2026-12-09", "from_report": "007",
             "current_report": "007", "stale": False, "html": "<h2>Process Overview</h2>",
             "building": None}
    state.update(over)
    return json.dumps(state)


def _prep(scenario: str, *, real_report: bool = False) -> list:
    """Interview prep's code under node. `real_report` runs app.js's own
    showReportBody (and what it calls) in place of the stub that counts calls,
    for the race between a report answering late and the prep put in its place."""
    js = _js()
    names = (*_KIT_FUNCTIONS, *_PREP_FUNCTIONS)
    if real_report:
        names += ("showReportBody", "reportMissing", "escapeHtml")
        report = ("let __reportShown = 0;\n"
                  "els.reportLink = { hidden: false };\n")
    else:
        report = "let __reportShown = 0;\nasync function showReportBody() { __reportShown += 1; }\n"
    funcs = "\n".join(_js_function(n, js) for n in names)
    program = (_KIT_DOM + report
               + funcs + "\n" + _js_block("const kitUi = {", js) + "\n"
               + _js_block("const KIT_DONE = {", js) + "\n"
               + _js_block("const prepUi = {", js) + "\n"
               + _declarations(js, (*_KIT_DECLS, *_PREP_DECLS)) + "\n"
               + "const __prep = () => ({ msg: prepUi.msg.textContent, cls: prepUi.msg.className,"
               " panel: prepUi.panel.hidden, bar: prepUi.bar.hidden ? null : prepUi.bar.textContent,"
               " start: prepUi.start.textContent, disabled: prepUi.start.disabled,"
               " hint: prepUi.hint.textContent, watching: prepUi.watching,"
               " progress: prepUi.progress.hidden ? null : prepUi.progress.textContent,"
               " shown: els.reportBody._html, asked: __asked.map((a) => a.method + ' ' + a.url),"
               " bodies: __asked.filter((a) => a.body).map((a) => a.body) });\n"
               # As a report opening leaves it: the page's own `hidden` attributes.
               + "resetPrep();\n")
    return _run_node(program, scenario)


class TestThePrepOnThePage:
    def test_a_prep_on_disk_shows_its_bar_and_its_view(self):
        bar, viewed, back = _prep(f"""
          selectedJob = __job();
          __answer = () => __json(200, {_prep_state()});
          await loadPrepFor(selectedJob);
          __out.push(__prep());
          __flat(prepUi.bar).find((n) => n.textContent === "View").click();
          __out.push(Object.assign(__prep(), {{download: __flat(prepUi.bar).find(
            (n) => n.className === "kit-download").href}}));
          __flat(prepUi.bar).find((n) => n.textContent === "← Back to the evaluation").click();
          __out.push(Object.assign(__prep(), {{reports: __reportShown}}));
        """)
        assert bar["bar"] == "🎤 Interview prepprepared 2026-12-09View⬇ Download"
        assert bar["asked"] == ["GET /api/skills/prep/7?company=Acme&role=Analyst&url="
                                "https%3A%2F%2Fwww.linkedin.com%2Fjobs%2Fview%2F123&req="]
        assert bar["shown"] is None and bar["panel"] is True
        assert viewed["shown"] == "<h2>Process Overview</h2>"
        assert viewed["bar"].endswith("← Back to the evaluation⬇ Download")
        assert viewed["download"].startswith("/api/skills/prep/7/file?company=Acme&role=Analyst")
        assert back["reports"] == 1 and back["bar"].endswith("View⬇ Download")

    def test_a_prep_from_an_earlier_evaluation_says_so(self):
        (seen,) = _prep(f"""
          selectedJob = __job();
          __answer = () => __json(200, {_prep_state(stale=True, from_report="003",
                                                    current_report="007")})
          await loadPrepFor(selectedJob);
          __out.push(__prep());
        """)
        assert ("Made from an earlier evaluation of this role (#003); it has been evaluated "
                "again since (#007). Prepare again to use the new one.") in seen["bar"]

    def test_a_viewer_asks_for_nothing(self):
        (seen,) = _prep(f"""
          selectedJob = __job();
          prepUi.btn.classList.add(MODE_OFF);
          __answer = () => __json(200, {_prep_state()});
          await loadPrepFor(selectedJob);
          __out.push(__prep());
        """)
        assert seen["asked"] == [] and seen["bar"] is None

    def test_prepare_sends_the_row_and_the_notes_then_shows_the_prep(self):
        (seen,) = _prep(f"""
          selectedJob = __job();
          let __made = false;
          __answer = (url, opts) => {{
            if (url === "/api/skills/start") return __json(200, {{task_id: "t1"}});
            if (url.startsWith("/api/tasks/")) {{ __made = true;
              return __json(200, {{status: "done", steps: [], elapsed: 40, result: {{report_num: "007"}}}}); }}
            return __json(200, __made ? {_prep_state()} : {_prep_state(exists=False, ours=False,
                                                                       prepared_at="", html="")});
          }};
          await loadPrepFor(selectedJob);
          await togglePrep();
          prepUi.notes.value = "Zoom with Dana";
          await startPrep();
          await __settle();
          __out.push(__prep());
        """)
        assert seen["bodies"] == [{"skill": "interview-prep", "num": "7", "company": "Acme",
                                   "role": "Analyst",
                                   "url": "https://www.linkedin.com/jobs/view/123", "req": "",
                                   "notes": "Zoom with Dana", "force": False}]
        assert "GET /api/tasks/t1" in seen["asked"]
        assert seen["shown"] == "<h2>Process Overview</h2>" and seen["panel"] is True
        assert seen["watching"] is None and seen["progress"] is None

    def test_prepare_again_asks_first(self):
        declined, accepted = _prep(f"""
          selectedJob = __job();
          __answer = (url) => url === "/api/skills/start" ? __json(200, {{task_id: "t1"}})
            : url.startsWith("/api/tasks/") ? __json(200, {{status: "pending", steps: [], elapsed: 1}})
            : __json(200, {_prep_state()});
          await loadPrepFor(selectedJob);
          await togglePrep();
          __confirmAnswer = false;
          await startPrep();
          __out.push(Object.assign(__prep(), {{confirms: __confirms.slice()}}));
          __confirmAnswer = true;
          await startPrep();
          __out.push(__prep());
        """)
        assert declined["start"] == "↻ Prepare again" and declined["bodies"] == []
        assert declined["confirms"] == ["Prepare again? This replaces the interview prep you "
                                        "have for this role, and uses your AI key."]
        assert accepted["bodies"][0]["force"] is True and accepted["watching"] == "t1"

    def test_prepare_again_says_the_notes_are_not_kept(self):
        """The notes a prep was written from are not stored, so the box opens
        empty under Prepare again; without them the new prep loses the format
        and the people they named, and the form says so — only there."""
        again, fresh, other = _prep(f"""
          selectedJob = __job();
          for (const state of [{_prep_state()}, {_prep_state(exists=False, ours=False)},
                               {_prep_state(other_opening=True)}]) {{
            __answer = () => __json(200, state);
            resetPrep();
            await loadPrepFor(selectedJob);
            await togglePrep();
            __out.push(__prep());
          }}
        """)
        said = "Your notes aren't kept with a prep — paste them again to use them in the new one."
        assert f'"{said}";' in _js_const("PREP_NOTES_NOT_KEPT")
        assert again["start"] == "↻ Prepare again" and again["hint"].endswith(" " + said)
        assert again["hint"].startswith(_js_const("PREP_HINT").split('"')[1])
        assert said not in fresh["hint"] and said not in other["hint"]

    def test_a_prep_written_here_takes_its_notes_with_it(self):
        """Written in this view, the prep is shown and the panel put away; the
        notes it was written from go too, so Prepare again opens on the empty
        box its hint describes rather than the old notes under "paste them
        again". A prep that failed keeps them for the retry."""
        written, failed = _prep(f"""
          for (const outcome of ["done", "error"]) {{
            selectedJob = __job();
            resetPrep();
            let __made = false;
            __answer = (url) => {{
              if (url === "/api/skills/start") return __json(200, {{task_id: "t1"}});
              if (url.startsWith("/api/tasks/")) {{
                __made = outcome === "done";
                return __json(200, {{status: outcome, steps: [], elapsed: 40, error: "It failed."}});
              }}
              return __json(200, __made ? {_prep_state()} : {_prep_state(exists=False, ours=False,
                                                                         prepared_at="", html="")});
            }};
            await loadPrepFor(selectedJob);
            await togglePrep();
            prepUi.notes.value = "Zoom with Dana";
            await startPrep();
            await __settle();
            if (prepUi.panel.hidden) await togglePrep();
            __out.push(Object.assign(__prep(), {{notes: prepUi.notes.value}}));
          }}
        """)
        said = "Your notes aren't kept with a prep — paste them again to use them in the new one."
        assert written["shown"] == "<h2>Process Overview</h2>"
        assert written["start"] == "↻ Prepare again" and written["hint"].endswith(" " + said)
        assert written["notes"] == ""
        assert failed["notes"] == "Zoom with Dana" and failed["msg"] == "It failed."

    def test_an_agents_prep_is_offered_but_not_replaced(self):
        (seen,) = _prep(f"""
          selectedJob = __job();
          __answer = () => __json(200, {_prep_state(ours=False)});
          await loadPrepFor(selectedJob);
          await togglePrep();
          __out.push(__prep());
        """)
        assert seen["disabled"] is True and seen["start"] == "Prepare"
        assert seen["hint"] == ("This role's interview prep wasn't written here (an agent may "
                                "have written it, with web research), so it isn't replaced here.")
        assert "not written here · 2026-12-09" in seen["bar"]

    def test_on_a_hosted_board_a_prep_not_written_there_says_who_to_ask(self):
        """The server knows only that it didn't write it; an owner has no agent."""
        (seen,) = _prep(f"""
          CAPS = {{mode: {{kind: "owner"}}}};
          selectedJob = __job();
          __answer = () => __json(200, {_prep_state(ours=False)});
          await loadPrepFor(selectedJob);
          await togglePrep();
          __out.push(__prep());
        """)
        assert seen["hint"] == ("This role's interview prep wasn't written on this board, so "
                                "it isn't replaced. Ask whoever runs this server.")
        assert "agent" not in seen["hint"] and "agent" not in seen["bar"]

    def test_another_openings_prep_is_said_to_be_its(self):
        """Two openings with one title share a file: the other one's prep is
        not "an earlier evaluation of this role", and replacing it says whose
        it is."""
        (seen,) = _prep(f"""
          selectedJob = __job();
          __answer = (url) => url === "/api/skills/start" ? __json(200, {{task_id: "t1"}})
            : url.startsWith("/api/tasks/") ? __json(200, {{status: "pending", steps: [], elapsed: 1}})
            : __json(200, {_prep_state(other_opening=True, from_report="001",
                                       current_report="007")});
          await loadPrepFor(selectedJob);
          await togglePrep();
          const label = prepUi.start.textContent;
          await startPrep();
          __out.push(Object.assign(__prep(), {{label, confirms: __confirms.slice()}}));
        """)
        assert ("Written for another opening with the same title (evaluation #001); this "
                "role's is #007. Preparing here replaces it.") in seen["bar"]
        assert "earlier" not in seen["bar"] and seen["label"] == "Prepare"
        assert seen["confirms"] == ["Prepare for this role? The interview prep saved under this "
                                    "title was written for another opening with the same title; "
                                    "this replaces it, and uses your AI key."]
        assert seen["bodies"][0]["force"] is True

    def test_a_prep_from_a_higher_numbered_evaluation_is_not_called_earlier(self):
        (seen,) = _prep(f"""
          selectedJob = __job();
          __answer = () => __json(200, {_prep_state(stale=True, from_report="007",
                                                    current_report="003")});
          await loadPrepFor(selectedJob);
          __out.push(__prep());
        """)
        assert ("Made from evaluation #007, not this role's current one (#003). Prepare again "
                "to write it from that one.") in seen["bar"]
        assert "earlier" not in seen["bar"] and "again since" not in seen["bar"]

    def test_a_server_that_cant_prepare_says_why_and_posts_nothing(self):
        (seen,) = _prep(f"""
          CAPS = {{features: {{interview_prep: {{available: false, who: "admin",
                    message: "This server has no AI provider set up yet. Ask whoever runs this server to add one."}}}}}};
          selectedJob = __job();
          __answer = () => __json(200, {_prep_state(exists=False, ours=False, html="")});
          await loadPrepFor(selectedJob);
          await togglePrep();
          __out.push(__prep());
        """)
        assert seen["disabled"] is True and seen["panel"] is False
        assert seen["hint"] == ("This server has no AI provider set up yet. Ask whoever runs "
                                "this server to add one.")
        assert all(not a.startswith("POST") for a in seen["asked"])

    def test_a_gap_the_person_can_close_links_to_setup(self):
        (seen,) = _prep(f"""
          CAPS = {{features: {{interview_prep: {{available: false, who: "you",
                    message: "Add an AI key in ⚙ Setup to write interview prep."}}}}}};
          selectedJob = __job();
          __answer = () => __json(200, {_prep_state(exists=False, ours=False, html="")});
          await loadPrepFor(selectedJob);
          await togglePrep();
          __out.push(Object.assign(__prep(), {{links: __flat(prepUi.hint)
            .filter((n) => n.tagName === "a").map((n) => [n.textContent, n.href])}}));
        """)
        assert seen["disabled"] is True
        assert seen["hint"].startswith("Add an AI key in ⚙ Setup to write interview prep.")
        assert seen["links"] == [["→ ⚙ Setup", "/onboard"]]

    def test_a_reloaded_page_finds_its_prep_again(self):
        (seen,) = _prep(f"""
          selectedJob = __job();
          __answer = (url) => url.startsWith("/api/skills/prep/")
            ? __json(200, {_prep_state(exists=False, ours=False, html="", building="t9")})
            : __json(200, {{status: "pending", steps: ["Reading the evaluation"], elapsed: 3}});
          await loadPrepFor(selectedJob);
          await __settle();
          __out.push(__prep());
        """)
        assert seen["watching"] == "t9" and "GET /api/tasks/t9" in seen["asked"]
        assert seen["panel"] is False and seen["progress"].startswith("⏳ Reading the evaluation…")
        assert "interview prep usually takes a minute or two" in seen["progress"]

    def test_a_failed_prep_is_said_in_the_form_reopened(self):
        (seen,) = _prep(f"""
          selectedJob = __job();
          __answer = (url) => url.startsWith("/api/skills/prep/")
            ? __json(200, {_prep_state(exists=False, ours=False, html="", building="t9")})
            : __json(200, {{status: "error", steps: [], elapsed: 9,
                           error: "The AI couldn't finish your interview prep, so nothing was saved."}});
          await loadPrepFor(selectedJob);
          prepUi.panel.hidden = true;              // put away while it was being written
          await __settle();
          __out.push(__prep());
        """)
        assert seen["msg"] == "The AI couldn't finish your interview prep, so nothing was saved."
        assert "error" in seen["cls"] and seen["panel"] is False and seen["watching"] is None
        assert seen["disabled"] is False

    def test_lost_track_reads_the_prep_again(self):
        (seen,) = _prep(f"""
          selectedJob = __job();
          let __n = 0;
          __answer = (url) => url.startsWith("/api/skills/prep/")
            ? __json(200, (__n += 1) === 1
                ? {_prep_state(exists=False, ours=False, html="", building="t9")}
                : {_prep_state()})
            : __json(404, {{detail: "Unknown task"}});
          await loadPrepFor(selectedJob);
          await __settle();
          __out.push(__prep());
        """)
        assert seen["msg"].startswith("Lost track of the interview prep")
        assert [a for a in seen["asked"] if a.startswith("GET /api/skills/prep/")].__len__() == 2
        assert seen["bar"].startswith("🎤 Interview prepprepared 2026-12-09")

    def test_a_board_changed_under_the_tab_is_followed_once(self):
        (seen,) = _prep(f"""
          selectedJob = __job();
          __nextJobs = [__job({{num: 9}})];
          __answer = (url) => url.startsWith("/api/skills/prep/7")
            ? __json(409, {{detail: "The board changed"}}) : __json(200, {_prep_state()});
          await loadPrepFor(selectedJob);
          __out.push(Object.assign(__prep(), {{num: selectedJob.num, reloads: __reloads}}));
        """)
        assert seen["reloads"] == 1 and seen["num"] == 9
        assert [a.split("?")[0] for a in seen["asked"]] == ["GET /api/skills/prep/7",
                                                            "GET /api/skills/prep/9"]
        assert seen["bar"] is not None

    def test_a_board_changed_while_the_prep_was_written_is_followed_too(self):
        """Every read follows the row, the one after a prep is written
        included: it said the board "has been reloaded" when nothing had been,
        and the prep just written was not shown."""
        (seen,) = _prep(f"""
          selectedJob = __job();
          __nextJobs = [__job({{num: 9}})];
          __answer = (url) => url === "/api/skills/start" ? __json(200, {{task_id: "t1"}})
            : url.startsWith("/api/tasks/") ? __json(200, {{status: "done", steps: [], elapsed: 30}})
            : url.startsWith("/api/skills/prep/7") && __asked.length > 1
              ? __json(409, {{detail: "The board changed since this page loaded — it has been reloaded; open the interview prep again."}})
            : __json(200, url.startsWith("/api/skills/prep/9") ? {_prep_state()}
                         : {_prep_state(exists=False, ours=False, html="")});
          await loadPrepFor(selectedJob);
          await togglePrep();
          await startPrep();
          await __settle();
          __out.push(Object.assign(__prep(), {{num: selectedJob.num, reloads: __reloads}}));
        """)
        assert seen["reloads"] == 1 and seen["num"] == 9
        assert seen["shown"] == "<h2>Process Overview</h2>" and seen["msg"] == ""
        assert seen["bar"].startswith("🎤 Interview prepprepared 2026-12-09")

    def test_a_row_gone_from_the_board_closes_the_pane_and_says_why(self):
        (seen,) = _prep(f"""
          selectedJob = __job();
          __nextJobs = [];
          __answer = () => __json(409, {{detail: "The board changed — it has been reloaded."}});
          await loadPrepFor(selectedJob);
          __out.push(Object.assign(__prep(), {{closed: __closed, action: __action}}));
        """)
        assert seen["closed"] == 1
        assert seen["action"] == {"text": "The board changed — it has been reloaded.",
                                  "kind": "error"}
        assert len(seen["asked"]) == 1

    def test_a_row_the_server_cant_place_is_not_a_board_that_changed(self):
        """A 409 for a row the reload shows at its number, as it was (today a
        company and title that both read as empty to the board's identity key,
        such as "—" / "—", with no letter or digit in any script): read again, every open
        reloaded the board and every click on the button did again and said
        "the board changed … reloaded". One reload as the role opens; the form
        says what is, Prepare is off, and a click reads nothing. The next role
        opened starts afresh."""
        unplaced = json.loads(_js_const("PREP_UNPLACED").split("=", 1)[1].strip().rstrip(";"))
        opened, clicked, other = _prep(f"""
          const row = {{company: "—", role: "—"}};
          selectedJob = __job(row);
          __nextJobs = [__job(row)];
          __answer = () => __json(409, {{detail: "The board changed since this page loaded (a Refresh brought new roles) — it has been reloaded; open the interview prep again."}});
          await loadPrepFor(selectedJob);
          __out.push(Object.assign(__prep(), {{reloads: __reloads, closed: __closed}}));
          await togglePrep();
          await startPrep();
          __out.push(Object.assign(__prep(), {{reloads: __reloads}}));
          resetPrep();
          selectedJob = __job();
          __nextJobs = [selectedJob];
          __answer = () => __json(200, {_prep_state()});
          await loadPrepFor(selectedJob);
          await togglePrep();
          __out.push(Object.assign(__prep(), {{reloads: __reloads}}));
        """)
        assert opened["reloads"] == 1 and opened["closed"] == 0
        assert opened["bar"] is None and opened["panel"] is True and opened["msg"] == ""
        assert [a.split("?")[0] for a in opened["asked"]] == ["GET /api/skills/prep/7"]
        assert clicked["reloads"] == 1 and clicked["asked"] == opened["asked"]
        assert clicked["panel"] is False and clicked["msg"] == ""
        assert clicked["hint"] == unplaced and clicked["disabled"] is True
        assert "changed" not in clicked["hint"]
        assert other["reloads"] == 1 and other["bar"] is not None
        assert other["disabled"] is False and other["hint"] != unplaced

    def test_the_button_says_why_the_prep_couldnt_be_read(self):
        """A read that failed as the role opened leaves no bar; opening the
        form reads it again, so the form says why."""
        (seen,) = _prep(f"""
          selectedJob = __job();
          __answer = () => __json(500, {{}});
          await loadPrepFor(selectedJob);
          const quiet = prepUi.msg.textContent;
          await togglePrep();
          __out.push(Object.assign(__prep(), {{quiet}}));
        """)
        assert seen["quiet"] == "" and seen["bar"] is None
        assert [a.split("?")[0] for a in seen["asked"]] == ["GET /api/skills/prep/7"] * 2
        assert seen["msg"] == ("The server couldn't do that (error 500) — the terminal running "
                               "the UI says why.")
        assert "error" in seen["cls"] and seen["panel"] is False

    def test_notes_at_the_limit_say_so(self):
        """The box's maxlength cuts a long paste without a word; the form says it."""
        full, shorter, other = _prep("""
          selectedJob = __job();
          prepUi.notes.maxLength = 4000;
          prepUi.notes.value = "x".repeat(4000);
          notePrepNotesCap();
          __out.push(__prep());
          prepUi.notes.value = "x".repeat(3999);
          notePrepNotesCap();
          __out.push(__prep());
          showPrepMessage("Something else went wrong.", "error");
          notePrepNotesCap();
          __out.push(__prep());
        """)
        assert full["msg"] == ("Your notes reached the 4,000-character limit, so anything past "
                               "it was left out — keep the part about who you're meeting and "
                               "the format.")
        assert "warn" in full["cls"]
        assert shorter["msg"] == "" and other["msg"] == "Something else went wrong."

    def test_links_in_the_prep_open_beside_the_board(self):
        """The research list is a list of links to follow; each one opened in
        the board's own tab left the role."""
        (seen,) = _prep(f"""
          selectedJob = __job();
          const link = {{target: "", rel: ""}};
          __anchors.push(link);
          __answer = () => __json(200, {_prep_state()});
          await loadPrepFor(selectedJob);
          showPrep();
          __out.push(link);
        """)
        assert seen == {"target": "_blank", "rel": "noopener noreferrer"}

    def test_a_report_answering_late_does_not_replace_the_prep(self):
        """The report is asked for as the role opens; when it answers after the
        prep was put in its place, the prep stays."""
        prep, control = _prep(f"""
          for (const viewPrep of [true, false]) {{
            resetPrep();
            selectedJob = __job();
            let release = null;
            __answer = (url) => url.startsWith("/api/reports/")
              ? new Promise((done) => {{ release = () => done({{ ok: true, status: 200,
                  redirected: false, text: async () => "<p>the evaluation</p>" }}); }})
              : __json(200, {_prep_state()});
            const loading = showReportBody(selectedJob);
            await loadPrepFor(selectedJob);
            if (viewPrep) showPrep();
            release();
            await loading;
            __out.push(els.reportBody._html);
          }}
        """, real_report=True)
        assert prep == "<h2>Process Overview</h2>"
        assert control == "<p>the evaluation</p>"


def test_a_prep_another_tab_made_is_read_again_after_the_refusal():
    (seen,) = _prep(f"""
      selectedJob = __job();
      __nextJobs = [__job()];
      let __there = false;
      __answer = (url) => url === "/api/skills/start"
        ? (__there = true, __json(409, {{detail: "Interview prep for this role already exists — Prepare again to replace it."}}))
        : __json(200, __there ? {_prep_state()} : {_prep_state(exists=False, ours=False, html="")});
      await loadPrepFor(selectedJob);
      await togglePrep();
      await startPrep();
      __out.push(__prep());
    """)
    assert seen["msg"].startswith("Interview prep for this role already exists")
    assert seen["start"] == "↻ Prepare again" and seen["bar"].startswith("🎤 Interview prep")


# ── one application's card, run under node ───────────────────────────────────

_CARD = {
    "state": "open", "why": "", "refused": "", "elsewhere": None, "stopped": False, "sent_today": 1, "per_day": 5,
    "hidden_check": True, "status": "Evaluated", "score": 4.4, "area": "", "facts": {}, "ask_first": "", "task": None,
    "url": "https://job-boards.greenhouse.io/acme/jobs/1", "sent_at": "", "company": "Acme", "title": "Analyst", "place": "",
    "again": True, "only_self_id": False, "kit": True, "asks": [], "items": [], "files": [], "pictures": {}, "check": False,
    "later": False, "waiting": True, "shown": "d1", "by": "", "auto": {"goes": "", "why": "", "later": False}}


def _card(state="open", **over) -> str:
    """A card as GET /api/application/{num} answers it, as a JS expression."""
    return json.dumps({**_CARD, "state": state, **over})


def _question(id_, state="needed", **over) -> dict:
    return {"id": id_, "label": f"Question {id_}", "hint": "", "after": "", "note": "", "kind": "text", "options": [],
            "required": True, "max": 0, "self_id": False, "status": "blank", "state": state, "answer": "", "basis": "",
            "fixed": "", "changed": False, **over}


def _application(scenario: str, more: str = "") -> list:
    """All of application.js, over app.js's own helpers, with `more` after it."""
    js = _js()
    dom = _KIT_DOM.replace("function resetApplication() {}\n", "").replace(
        "contains: (c) => classes.has(c) },", "contains: (c) => classes.has(c), toggle() {} }, scrollIntoView() {},\n"
        "    get firstChild() { return this.children[0]; },")
    return _run_node(dom + "\n".join(_js_function(n, js) for n in _KIT_FUNCTIONS) + "\n"
                     + _js_block("const kitUi = {", js) + "\n" + _js_block("const KIT_DONE = {", js) + "\n"
                     + _declarations(js, _KIT_DECLS) + "\nconst escapeHtml = String, escapeAttr = String;\n"
                     + (STATIC / "application.js").read_text(encoding="utf-8") + """
      const prepUi = {};
      let __renders = 0;
      function render() { __renders += 1; }
      const __button = (label, at = appUi.panel) => __flat(at).find(
        (n) => n.tagName === "button" && n.textContent === label);
      const __labels = () => __flat(appUi.panel).filter((n) => n.tagName === "button" && !n.disabled).map((n) => n.textContent);
      const __text = () => appUi.panel.textContent;
      const __posts = () => __asked.filter((a) => a.method === "POST").map((a) => [a.url.split("/").pop(), a.body]);
      async function __open(card) {
        selectedJob = __job();
        JOBS = __nextJobs = [selectedJob];
        __answer = (url) => __json(200, card);
        await openApplication(selectedJob);
        __asked.length = 0;
      }
    """ + more, scenario)


class TestTheApplicationCard:
    @pytest.mark.parametrize("card,offered", [
        (_card(""), ["Fill in the form"]),
        (_card("", refused="Not this one."), ["📋 Open the apply kit"]),
        (_card("open"), ["↻ Start again with the kit as it is now", "✕ Skip this role"]),
        (_card("open", waiting=False), ["Fill in the form", "↻ Start again with the kit as it is now", "✕ Skip this role"]),
        (_card("open", kit=False), ["Carry on", "✕ Skip this role"]),
        (_card("ready", waiting=False), ["Approve and send", "↻ Start again with the kit as it is now", "✕ Skip this role"]),
        (_card("ready", stopped=True), ["↻ Start again with the kit as it is now", "✕ Skip this role"]),
        (_card("ready", stopped=True, own_resume=True), ["↻ Start again with the apply kit", "✕ Skip this role"]),
        (_card("ready", refused="Not today."), ["✕ Skip this role"]),
        (_card("open", refused="On your never-apply list.", items=[_question("a")]), ["📋 Open the apply kit", "✕ Skip this role"]),
        (_card("open", refused="Skipped.", status="SKIP"), ["📋 Open the apply kit"]),
        (_card("ready", waiting=False, auto={"goes": "2026-12-29T14:00:00", "why": "", "later": False}),
         ["Don't send this one", "Send it now", "↻ Start again with the kit as it is now", "✕ Skip this role"]),
        (_card("ready", waiting=False, auto={"goes": "", "why": "3 went today.", "later": True}),
         ["Don't send this one", "Send it now", "↻ Start again with the kit as it is now", "✕ Skip this role"]),
        (_card("ready", waiting=False, auto={"goes": "", "why": "Its score is under 4.", "later": False}),
         ["Approve and send", "↻ Start again with the kit as it is now", "✕ Skip this role"]),
        (_card("open", waiting=False, auto={"goes": "", "why": "", "later": True}),
         ["Fill in the form", "↻ Start again with the kit as it is now", "✕ Skip this role", "Don't send this one"]),
        (_card("approved"), ["Send it now", "Don't send this one"]),
        (_card("approved", by="auto", task={"id": "t1", "doing": "send"}), ["Don't send this one"]),
        (_card("sending"), []),
        (_card("applied", status="Applied", sent_at="2026-12-29T10:00:00"), []),
        (_card("applied", sent_at="2026-12-29T10:00:00"), ["✓ Mark Applied"]),
        (_card("unconfirmed", sent_at="2026-12-29T10:00:00"), ["✓ Mark Applied", "✕ Skip this role"]),
        (_card("by hand", why="No."), ["📋 Open the apply kit", "Try again", "✕ Skip this role"]),
        (_card("by hand", again=False, sent_at="2026-12-29T10:00:00"), ["📋 Open the apply kit", "✕ Skip this role"]),
    ])
    def test_what_each_state_offers(self, card, offered):
        assert _application(f"await __open({card}); __out.push(__labels());") == [offered]

    @pytest.mark.parametrize("on,editing,reads", [(True, 1, True), (True, 0, False), (False, 1, False)])
    def test_while_an_answer_is_being_changed_the_board_knows_it_is_open(self, on, editing, reads):
        """Auto leaves one alone whose card was opened in the last ten minutes."""
        card = _card("ready", waiting=False, auto={"goes": "2026-12-29T14:00:00", "why": "", "later": False})
        read, kept = _application(f"""
          document.querySelector = () => null;
          CAPS = {{ auto: {json.dumps(on)} }};
          await __open({card});
          JOBS[0].application = "ready";
          loadJobs = async () => {{ JOBS = [{{ ...__job(), application: "ready" }}]; }};      // new rows each time, as the board's
          appUi.editing = {editing};
          const before = appUi.panel.children[0];
          for (let i = 0; i < 60; i++) {{ __now += 10000; await rereadSends(); await __settle(); }}
          __out.push(__asked.length, appUi.panel.children[0] === before);
        """)
        assert (read >= 5) is reads and (reads or read == 0) and kept

    @pytest.mark.parametrize("tag", ["ready", "not sent"])
    def test_with_auto_on_an_open_page_learns_that_one_went(self, tag):
        """One that didn't go today may go by itself tomorrow, and its row would invite them to apply by hand."""
        assert _application(f"""
          document.querySelector = () => null;
          CAPS = {{ auto: true }};
          let gone = false;
          JOBS = [{{ ...__job(), application: "{tag}" }}];
          loadJobs = async () => {{ JOBS = [gone ? {{ ...__job(), application: "", status: "Applied" }} : {{ ...__job(), application: "{tag}" }}]; }};
          for (let i = 0; i < 24; i++) {{ __now += 10000; gone = i > 10; await rereadSends(); await __settle(); }}
          __out.push(JOBS[0].application, JOBS[0].status);
        """) == ["", "Applied"]

    @pytest.mark.parametrize("by", ["", "auto"])
    def test_one_that_wanted_a_code_claims_nothing_the_person_did(self, by):
        """Auto may have sent it: they tried nothing, and approved nothing before."""
        card = _card("by hand", by=by, waiting=False, wanted_code=True, again=True, sent_at="2026-12-29T10:00:00", why="No code.")
        text = _application(f"await __open({card}); __out.push(__text());")[0]
        assert "What was filled in" in text and "Nothing is sent before you approve it." in text
        assert "you tried" not in text and "approve it again" not in text

    def test_one_left_for_later_says_so(self):
        text = _application(f"await __open({_card('open', kit=False, parked=True)}); __out.push(__text());")[0]
        assert "left for later" in text and "cut short" not in text

    def test_a_messages_link_opens_that_role_and_its_card(self):
        """From the table; a role that has moved on too; one that is gone; and one with no report to open."""
        got = _application("""
          const said = [];
          showAction = (text) => said.push(text);
          selectedNum = null;
          view = "table";
          openReport = (job) => { selectedJob = job; resetApplication(); };
          const go = async (search, tag) => {
            globalThis.location = { search };
            JOBS = [{ ...__job(), application_ref: "aaaa" }, { ...__job(), report_num: "", application_ref: "dddd" },
                    { ...__job(), num: "8", report_num: "008", application_ref: "bbbb", application: tag }];
            selectedJob = null; view = "table"; __asked.length = 0; said.length = 0;
            openLinkedApplication();
            await __settle();
            __out.push([selectedJob && selectedJob.num, view, __asked.map((a) => a.url.split("?")[0]), said.length]);
          };
          __answer = () => __json(200, %s);
          await go("?application=bbbb", "ready");
          await go("?application=bbbb", "");
          await go("?application=cccc", "ready");
          await go("", "ready");
          await go("?application=dddd", "ready");
          appUi.btn.classList.add(MODE_OFF);       // another device on the home network
          await go("?application=bbbb", "ready");
          await go("", "ready");
        """ % _card("ready", waiting=False))
        assert got == [["8", "ready", ["/api/application/8"], 0], ["8", "table", ["/api/application/8"], 0],
                       [None, "table", [], 1], [None, "table", [], 0], [None, "table", [], 1], [None, "table", [], 1], [None, "table", [], 0]]

    def test_a_hosted_card_names_no_file_and_says_who_could_read_the_answers(self):
        def said(kind):
            return _application(f"""
              CAPS = {{mode: {{kind: "{kind}"}}}};
              await __open({_card("", hidden_check=False)});
              __out.push(__text());
              const section = document.createElement("div");
              editSelfId({_card("open")}, section, []);
              __out.push(section.textContent);""")
        card, answers = said("owner")
        assert "ask whoever runs this server" in card and "hidden_check" not in card and "in its backups" in answers
        card, answers = said("local")
        assert "hidden_check: send" in card and "whoever runs" not in card + answers

    def test_the_card_says_what_has_changed_around_it(self):
        def shown(state="ready", **card):
            return _application(f'await __open({_card(state, waiting=False, **card)}); __out.push(__text());')[0]
        closed, last = "The posting has closed", "What became of your last yes: It has changed."
        assert closed in shown(closed=True) and last in shown(last="It has changed.")
        assert closed not in (plain := shown()) and "last yes" not in plain

    def test_one_left_to_the_person_is_on_the_list_only_where_the_server_says_so(self):
        def tag(**card):
            return _application(f'await __open({_card("by hand", waiting=False, **card)}); __out.push(appUi.job.application || "");')
        assert tag(listed=True) == ["by hand"] and tag(listed=False) == [""]

    @pytest.mark.parametrize("state", ["open", "ready"])
    def test_nor_does_opening_one_put_it_back_on_the_list(self, state):
        """One for a job in another country, or with no place to wait yet, is off it."""
        def tag(listed):
            return _application(f'await __open({_card(state, waiting=False, listed=listed)}); __out.push(appUi.job.application || "");')
        assert tag(True) == [state] and tag(False) == [""]

    def test_nor_one_that_was_stopped(self):
        def tag(listed):
            card = _card("ready", waiting=False, listed=listed, why="It was stopped before it was sent.")
            return _application(f'await __open({card}); __out.push(appUi.job.application || "");')
        assert tag(True) == ["not sent"] and tag(False) == [""]

    def test_a_new_resume_is_said_beside_the_old_one(self):
        def shown(outdated):
            card = _card("ready", waiting=False, outdated=outdated, files=[{"which": "resume", "name": "R.pdf", "label": "R", "url": "/x"}])
            return _application(f'await __open({card}); __out.push(__text().includes("has changed since these went in"));')
        assert shown(True) == [True] and shown(False) == [False]

    def test_approve_sends_back_what_was_shown_and_can_be_taken_back(self):
        """Once it is approved the card is read again, since only that one offers the way back."""
        ready, waiting = _card("ready", waiting=False), _card("approved", task={"id": "t1", "doing": "send"})
        got = _application(f"""
          await __open({ready});
          __answer = (url, o) => (o ? __json(200, {{ task_id: "t1" }}) : url.includes("/tasks/")
            ? __json(200, {{ status: "pending", steps: [], elapsed: 1 }}) : __json(200, {waiting}));
          await __button("Approve and send").click();
          await __settle();
          __out.push(__posts(), __labels(), __text().includes("On its way"));
        """)
        ident = {"num": "7", "company": "Acme", "role": "Analyst", "url": "https://www.linkedin.com/jobs/view/123", "req": ""}
        assert got == [[["send", {**ident, "shown": "d1"}]], ["Don't send this one"], True]

    def test_a_double_tap_is_one_request(self):
        got = _application(f"""
          await __open({_card("ready", waiting=False)});
          __answer = () => new Promise(() => {{}});
          const b = __button("Approve and send");
          b.click(); b.click();
          await __settle();
          __out.push(__posts().length, b.disabled);
        """)
        assert got == [1, True]

    def test_nothing_is_approved_while_an_answer_is_unsaved(self):
        card = _card("ready", waiting=False, items=[_question("a", "filled", answer="Old", shown="Old")])
        got = _application(f"""
          await __open({card});
          await __button("✎ Edit").click();
          __out.push(__button("Approve and send").disabled, __labels(), appUi.unsaved.hidden);
          await __button("Cancel").click();
          __out.push(__button("Approve and send").disabled, appUi.unsaved.hidden);
        """)
        assert got == [True, ["Save", "Cancel"], False, False, True]

    def test_an_answered_question_keeps_its_place(self):
        """The next one must not slide under a thumb that is still tapping."""
        a, b = _question("a", "draft", answer="Drafted."), _question("b", "draft", answer="Another.")
        got = _application(f"""
          await __open({_card(items=[a, b])});
          __answer = () => __json(200, {_card(items=[{**a, "state": "filled"}, b])});
          await __button("✓ Approve").click();
          const boxes = __flat(appUi.panel).filter((n) => n.className === "kit-question");
          __out.push(__posts()[0][1].answer, boxes.map((n) => n.textContent));
        """)
        assert got[0] == "Drafted."
        assert [t.split(" *")[0] for t in got[1]] == ["Question a", "Question b"] and "✓ Approve" not in got[1][0]

    @pytest.mark.parametrize("question,buttons,sends", [
        (_question("a", kind="choice", options=["Yes", "No"]), ["Yes", "No"], "Yes"),
        (_question("a", kind="choices", options=["I agree."]), ["☑ Tick this"], "I agree."),
        (_question("a", kind="choices", options=["I agree " + "x" * 80]), ["✎ Answer"], None),
        (_question("a", kind="choices", options=["Go", "Rust"], required=False), ["✎ Answer", "Leave it blank"], None),
        (_question("a", kind="choice", options=["A", "B", "C", "D"]), ["✎ Answer"], None)])
    def test_one_tap_where_the_form_gives_the_answers(self, question, buttons, sends):
        got = _application(f"""
          await __open({_card(items=[question])});
          const box = __flat(appUi.panel).find((n) => n.className === "kit-question");
          const there = __flat(box).filter((n) => n.tagName === "button");
          __out.push(there.map((n) => n.textContent));
          await there[0].click();
          __out.push(__posts().map(([, body]) => body.answer));
        """)
        assert got == [buttons, [sends] if sends else []]

    @pytest.mark.parametrize("state,line", [("needed", "I agree to arbitration."), ("blank", "Send me offers."),
                                            ("needed", "I agree to " + "a long line " * 9)])
    def test_a_box_to_tick_says_what_it_is_a_yes_to(self, state, line):
        """Its heading is the question's label, and the line itself its one choice."""
        item = _question("a", state, label="Acknowledgement", kind="choices", options=[line])
        (text,) = _application(f"await __open({_card(items=[item])}); __out.push(__text());")
        assert text.count(line) == 1

    def test_a_second_tap_says_yes_to_nothing_that_has_just_moved_up(self):
        a, b = _question("a", "draft", answer="Drafted."), _question("b", "draft", answer="Another.")
        got = _application(f"""
          await __open({_card(items=[a, b])});
          __answer = () => __json(200, {_card(items=[{**a, "state": "filled"}, b])});
          await __button("✓ Approve").click();
          __out.push(__labels());
          for (const t of __timers.splice(0)) t();
          __out.push(__labels().includes("✓ Approve"), __posts().length);
        """)
        assert got == [[], True, 1]

    def test_a_run_whose_end_cannot_be_read_leaves_the_card_usable(self):
        got = _application(f"""
          await __open({_card("ready", waiting=False)});
          __answer = (url, o) => (o ? __json(200, {{ task_id: "t1" }}) : url.includes("/tasks/")
            ? __json(200, {{ status: "done", result: {{}} }}) : __json(502, {{}}));
          await __button("Approve and send").click();
          for (let i = 0; i < 5; i += 1) {{ await __settle(); for (const t of __timers.splice(0)) t(); }}
          __out.push(appUi.msg.className, appUi.msg.hidden, appUi.msg.textContent.length > 10, appUi.watching, __labels().length > 0);
        """)
        assert got == ["kit-msg error", False, True, None, True]

    def test_nothing_being_typed_is_lost(self):
        me = [_question("a", "filled", answer="Old"), _question("g", "blank", label="Gender", self_id=True, required=False)]
        got = _application(f"""
          await __open({_card(items=me, waiting=False)});
          await __button("✎ Edit").click();
          __answer = () => __json(200, {{ stopped: true, on_its_way: true }});
          await pressStopSwitch();
          __out.push(appUi.editing, __asked.length, __action.text.includes("can't be called back"));
          await __button("Answer them instead").click();
          const cancels = __flat(appUi.panel).filter((n) => n.tagName === "button" && n.textContent === "Cancel");
          cancels[cancels.length - 1].click();
          __out.push(appUi.editing, __text().includes("Save or cancel the other answer"));
        """)
        assert got == [1, 1, True, 2, True]

    @pytest.mark.parametrize("card,tag", [
        (_card("ready"), "ready"), (_card("ready", why="Stopped."), "not sent"), (_card("open"), "open"), (_card("applied"), ""),
        (_card("approved"), "not sent"), (_card("approved", held=True), "approved"), (_card("approved", task={"id": "t", "doing": "send"}), "approved")])
    def test_the_list_learns_what_the_card_says(self, card, tag):
        got = _application(f"""
          await __open({card});
          const first = __renders;
          __answer = () => __json(200, {card});
          await loadApplication(appUi.job, appUi.view);
          __out.push(appUi.job.application || "", first, __renders);
        """)
        assert got == [tag, *([1, 1] if tag else [0, 0])]

    @pytest.mark.parametrize("before", [True, False])
    @pytest.mark.parametrize("opens,item", [("✎ Edit", _question("a", "filled", answer="Old")), (
        "Answer them instead", _question("g", "blank", label="Gender", self_id=True, required=False))])
    def test_cancelling_an_edit_does_not_undo_the_switch(self, before, opens, item):
        """The card on the screen is from before it was pressed."""
        got = _application(f"""
          await __open({_card(items=[item], waiting=False, stopped=before)});
          await __button({json.dumps(opens)}).click();
          __answer = (url) => __json(200, url.endsWith("/stop") ? {{ stopped: {json.dumps(not before)} }}
            : {_card(items=[item], waiting=False, stopped=not before)});
          await pressStopSwitch();
          __asked.length = 0;
          await __button("Cancel").click();
          await __settle();
          __out.push(CAPS.applications_stopped, appUi.stop.textContent.includes("switch back on"),
                     __text().includes("Applications are stopped."), __asked.length);
        """)
        assert got == [not before, not before, not before, 1]

    def test_the_list_after_stop(self):
        got = _application(f"""
          await __open({_card("open")});
          JOBS.push({{ ...__job(), num: "8", application: "approved" }}, {{ ...__job(), num: "9", application: "sending" }});
          __answer = (url) => __json(200, url.endsWith("/stop") ? {{ stopped: true }} : {_card("open", stopped=True)});
          await pressStopSwitch();
          __out.push(JOBS.map((j) => j.application));
        """)
        assert got == [["open", "not sent", "sending"]]

    @pytest.mark.parametrize("ends", ["done", "error"])
    def test_a_send_is_followed_to_its_end_with_its_card_closed(self, ends):
        got = _application(f"""
          await __open({_card("ready", waiting=False)});
          let status = "pending";
          __answer = (url, o) => (o ? __json(200, {{ task_id: "t1" }}) : url.includes("/tasks/")
            ? __json(200, {{ status, result: {{}}, error: "No.", steps: [], elapsed: 1 }})
            : __json(200, {_card("approved", task={"id": "t1", "doing": "send"})}));
          await __button("Approve and send").click();
          await __settle();
          resetApplication();
          const before = __reloads;
          __nextJobs = [{{ ...__job(), status_canonical: "Applied", application: "" }}];
          status = {json.dumps(ends)};
          for (let i = 0; i < 3; i += 1) {{ for (const t of __timers.splice(0)) t(); await __settle(); }}
          __out.push(__reloads - before, selectedJob === JOBS[0], els.reportStatus.value, appUi.panel.hidden, __timers.length);
        """)
        assert got == [1, True, "Applied", True, 0]

    CODE = {"to": "p***@example.com", "length": 8, "wrong": False, "until": "2026-12-30T10:00:00+00:00"}
    SENDING = {"id": "t1", "doing": "send"}

    def test_the_code_is_asked_for_again_after_a_lost_request(self):
        """The one that would have shown the box. And what they type there stays."""
        got = _application(f"""
          await __open({_card("ready", waiting=False, check=True)});
          let lost = true, steps = [];
          __answer = (url, o) => (o ? __json(200, {{ task_id: "t1" }}) : url.includes("/tasks/")
            ? __json(200, {{ status: "pending", steps, elapsed: 1 }})
            : !steps.length ? __json(200, {_card("approved", task=self.SENDING, check=True)})
            : lost ? Promise.reject(new TypeError("x")) : __json(200, {_card("code", task=self.SENDING, code=self.CODE)}));
          const look = async () => {{ for (const t of __timers.splice(0)) t(); await __settle(); }};
          const box = () => __flat(appUi.panel).find((n) => n.tagName === "input");
          await __button("Approve and send").click();
          await __settle();
          __out.push(__text().includes("Keep this page open"));
          steps = ["Waiting for the code from your email"];
          await look();
          __out.push(Boolean(box()), appUi.msg.hidden);
          lost = false;
          await look();
          __out.push(Boolean(box()), appUi.msg.hidden, __text().includes("Nothing more is sent"));
          box().value = "AB";
          await look();
          __out.push(box().value);
          await __open({_card("code", task=self.SENDING, code=self.CODE)});       // by the message's link, after a wrong one
          steps = ["a", "b", "c"];
          __answer = (url) => url.includes("/tasks/") ? __json(200, {{ status: "pending", steps, elapsed: 1 }}) : __json(200, {_card("code", task=self.SENDING, code=self.CODE)});
          box().value = "AB12";
          await look();
          __out.push(box().value);
        """)
        assert got == [True, False, False, True, True, True, "AB", "AB12"]

    @pytest.mark.parametrize("held,where", [(True, "in the terminal"), (False, "other row")])
    def test_a_code_that_is_asked_for_elsewhere(self, held, where):
        got = _application(f"""
          await __open({_card("code", held=held, code=self.CODE)});
          __out.push(__text().includes({json.dumps(where)}), __flat(appUi.panel).some((n) => n.tagName === "input"), JOBS[0].application || "");
        """)
        assert got == [True, False, "code" if held else ""]      # the notice opens the row that can take it

    def test_a_list_read_again_and_again_does_not_grow_its_filter(self):
        assert _run_node("""
          const option = () => ({});
          const document = { createElement: option };
          const els = { statusFilter: { children: [{ value: "" }], appendChild(o) { this.children.push(o); } } };
          let JOBS = [{ status: "Evaluated" }];
        """ + _js_function("populateStatusFilter", _js()), """
          populateStatusFilter();
          JOBS.push({ status: "Applied" });
          populateStatusFilter();
          __out.push(...els.statusFilter.children.map((o) => o.value));
        """) == ["", "Evaluated", "Applied"]

    def test_one_that_is_being_sent_is_looked_at_again(self):
        """The page was loaded again meanwhile, or another device has it. Not the one whose
        card is watched, nor while a card is being dragged or nobody is looking."""
        got = _application(f"""
          document.querySelector = () => dragged;
          let dragged = null;
          const look = async () => {{ const before = __reloads; await rereadSends(); return __reloads - before; }};
          JOBS = __nextJobs = [__job()];
          for (const tag of ["", "ready", "approved", "sending", "code", "by hand"]) {{ JOBS[0].application = tag; __out.push(await look()); }}
          JOBS[0].application = "code";
          dragged = {{}};
          __out.push(await look());
          dragged = null;
          document.hidden = true;
          __out.push(await look());
          document.hidden = false;
          await __open({_card("code", task=self.SENDING, code=self.CODE)});
          __out.push(await look());
          resetApplication();
          __out.push(await look());
        """)
        assert got == [0, 0, 1, 1, 1, 0, 0, 0, 0, 1]

    def test_with_auto_on_one_that_is_ready_is_looked_at_once_a_minute(self):
        """And its open card is read again only once its row says something new, since reading it puts off its going."""
        got = _application(f"""
          document.querySelector = () => null;
          await __open({_card("ready", waiting=False)});
          const look = async (at, says) => {{
            __now = at;
            __nextJobs = [{{ ...__job(), application: says }}];
            __asked.length = 0;
            const before = __reloads;
            await rereadSends();
            await __settle();
            return [__reloads - before, __asked.length];
          }};
          __out.push(await look(100000, "ready"));
          CAPS = {{ auto: true }};
          __out.push(await look(100000, "ready"), await look(130000, "ready"), await look(160000, "sending"));
        """)
        assert got == [[0, 0], [1, 0], [0, 0], [1, 1]]

    def test_the_board_says_a_code_is_wanted_while_its_card_is_not_open(self):
        got = _application(f"""
          const wanted = () => {{ showCodeWanted(); return !appUi.codeWanted.hidden; }};
          openReport = (job) => {{ selectedJob = job; resetApplication(); }};
          await __open({_card("code", task=self.SENDING, code=self.CODE)});
          __out.push(wanted());
          resetApplication();
          __out.push(wanted());
          JOBS = [{{ ...__job(), num: "8" }}, JOBS[0]];      // another role's card is open
          __answer = (url) => __json(200, url.includes("/8?") ? {_card("open")} : {_card("code", task=self.SENDING, code=self.CODE)});
          await openApplication(JOBS[0]);
          JOBS[1].application = "code";
          __out.push(wanted());
          appUi.codeWanted.onclick();
          await __settle();
          __out.push(appUi.job === JOBS[1], wanted());
          resetApplication();
          JOBS[1].application = "";
          __out.push(wanted());
        """)
        assert got == [False, True, True, True, False, False]

    def test_the_switch_ends_the_wait_for_a_code(self):
        got = _application(f"""
          await __open({_card("code", task=self.SENDING, code=self.CODE)});
          __answer = () => __json(200, {{ stopped: true, on_its_way: false }});
          await pressStopSwitch();
          __out.push(JOBS[0].application, __action.text.includes("yours to finish by hand"));
        """)
        assert got == ["by hand", True]

    def test_a_send_nobody_can_follow_says_nothing_on_another_card(self):
        got = _application(f"""
          await __open({_card("ready", waiting=False)});
          __answer = (url, o) => (o ? __json(200, {{ task_id: "t1" }}) : url.includes("/tasks/")
            ? __json(200, {{ status: "pending", steps: [], elapsed: 1 }}) : __json(200, {_card("approved")}));
          await __button("Approve and send").click();
          await __settle();
          await __open({_card("open")});
          __answer = () => __json(404, {{}});
          for (let i = 0; i < 3; i += 1) {{ for (const t of __timers.splice(0)) t(); await __settle(); }}
          __out.push(appUi.msg.hidden, appUi.progress.hidden, __labels().includes("✕ Skip this role"));
        """)
        assert got == [True, True, True]

    def test_a_skip_undone_at_the_status_box_brings_the_card_back(self):
        got = _application(f"""
          await __open({_card("open", refused="Skipped.", status="SKIP")});
          __answer = () => __json(200, {_card("open")});
          await rereadApplication();
          __out.push(__labels().includes("✕ Skip this role"), __text().includes("Skipped."));
        """)
        assert got == [True, False]
        js = _js()
        assert "changeStatus(selectedJob, newStatus).then(rereadApplication);" in js
        assert "if (job === appUi.job) rereadApplication();" in js

    def test_a_refused_card_asks_for_nothing(self):
        (text,) = _application(f'await __open({_card(refused="No.", items=[_question("a")])}); __out.push(__text());')
        assert "Needs your answers" not in text

    def test_skipping_one_that_may_have_been_sent_does_not_say_it_was_not(self):
        got = _application(f"""
          await __open({_card("unconfirmed", sent_at="2026-12-29T10:00:00")});
          await __button("✕ Skip this role").click();
          __out.push(appUi.msg.textContent);
          await __open({_card("open")});
          await __button("✕ Skip this role").click();
          __out.push(appUi.msg.textContent);
        """)
        assert got == ["Skipped.", "Skipped. Nothing is sent for it."]

    def test_the_other_roles_card_is_not_put_under_this_one(self):
        """They went on to a third role while the other one's report was loading."""
        got = _application(f"""
          await __open({_card("", elsewhere="9")});
          const other = {{ ...__job(), num: "9" }}, third = {{ ...__job(), num: "3" }};
          JOBS.push(other);
          openReport = async () => {{ selectedJob = third; }};
          showApplication({_card("", elsewhere="9")});
          await __button("Open it").click();
          __out.push(appUi.job.num);
        """)
        assert got == [7]

    def test_what_the_page_shows_is_what_is_sent_not_todays_answer(self):
        items = [_question("a", "filled", answer="New", shown="Old", changed=True), _question("b", "blank", answer="", shown=""),
                 _question("g", "blank", label="Gender", self_id=True, required=False, shown="")]
        (text,) = _application(f"await __open({_card('ready', waiting=False, items=items)}); __out.push(__text());")
        assert "Old" in text and "New" not in text and "has changed since" in text and "Left blank" in text
        assert "Gender: left blank" in text and "↻ Fill it in again" in text

    def test_markup_in_a_form_is_text(self):
        """The stub throws on innerHTML, and a link is only ever to the web or to a file of this application."""
        bad = "<img src=x onerror=alert(1)>"
        card = _card("ready", waiting=False, title=bad, url="javascript:alert(1)", asks=[{"text": bad, "why": "agree", "agreed": True}],
                     items=[_question("a", "filled", label=bad, shown=bad)], pictures={"filled": "https://elsewhere.example/x"},
                     files=[{"which": "resume", "label": "R", "name": bad, "note": "", "url": "//elsewhere.example/x", "text": bad}])
        got = _application(f"""
          await __open({card});
          __out.push(__flat(appUi.panel).filter((n) => n.tagName === "a" || n.tagName === "img").length, __text());
        """)
        assert got[0] == 0 and got[1].count(bad) == 6

    def test_a_board_that_cannot_be_reached_says_so(self):
        got = _application(f"""
          await __open({_card("ready", waiting=False)});
          __answer = () => {{ throw new TypeError("Failed to fetch"); }};
          await __button("Approve and send").click();
          __out.push(appUi.msg.className, appUi.msg.textContent, __button("Approve and send").disabled);
        """)
        assert got[0] == "kit-msg error" and "reach the server" in got[1] and got[2] is False

    def test_the_list_says_what_waits_and_puts_it_first(self):
        got = _application("""
          const row = (over) => Object.assign(__job(), over);
          __out.push(["ready", "not sent", "open", "approved", "sending", "unconfirmed", "", "whatever"].map(
            (application) => applicationTag(row({ application })).replace(/<[^>]*>/g, "").trim()));
          __out.push(applicationOf(row({ application: "ready", status_canonical: "SKIP" })));
          const goes = row({ application: "ready", application_goes: true });
          __out.push(applicationTag(goes).replace(/<[^>]*>/g, "").trim());
        """)
        assert got == [["✍ Waiting for your OK", "✍ Not sent", "✍ Not finished", "✍ Being sent", "✍ Being sent",
                        "✍ May have been sent", "", ""], "", "✍ Goes by itself"]

    def test_where_there_is_nowhere_to_fill_in_a_form_nothing_is_offered(self):
        got = _application("""
          for (const application of [undefined, { available: false, limits: ["no_forms"] }, { available: false, limits: [] }]) {
            CAPS = { features: { application } };
            applyApplicationFeature();
            __out.push([appUi.btn.hidden, appUi.stop.hidden]);
          }
        """)
        assert got == [[True, True], [True, True], [False, False]]

    def test_the_watch_outlasts_the_wait_for_a_turn(self):
        from pipeline import form_runner
        js = (STATIC / "application.js").read_text(encoding="utf-8")
        minutes = int(re.search(r"^const APPLICATION_WATCH_MS = (\d+) \* 60 \* 1000;", js, re.M).group(1))
        assert minutes * 60 > server._APPLICATION_TURN + form_runner.MAX_SECONDS + form_runner.CODE_SECONDS + 60

    def test_the_page_sends_only_what_the_routes_read(self):
        for request, body in ((server.ApplicationAnswerRequest, {"id", "question", "answer"}), (server.ApplicationAgreeRequest, {"text"}),
                              (server.ApplicationSelfIdRequest, {"answers"}), (server.ApplicationSendRequest, {"shown"})):
            assert set(request.model_fields) == {"num", "company", "role", "url", "req"} | body

    def test_it_says_which_answers_come_from_my_answers_and_which_could(self):
        items = [_question("a", "filled", status="usual", answer="Yes", source="work"), _question("b", near={"fact": "work", "text": ""}),
                 _question("c", near={"fact": "work", "text": "Your usual answer is “Yes”, but the job is in Canada."}, note="Only you.")]
        [text, asked] = _application(f"""
          await __open({_card(items=items)});
          const __opened = [];
          globalThis.openAnswers = () => __opened.push(1);
          __out.push(__text());
          __button("🗂 Answer once, in My answers").click();
          __out.push(__opened.length);
        """)
        assert "From My answers. A change here is for this application alone." in text and "One of this form's questions is asked" in text
        assert text.count("You can answer this once for every form") == 1 and "but the job is in Canada." in text and "Only you." not in text
        assert asked == 1

    @pytest.mark.parametrize("card,says,never", [
        (_card("ready", waiting=False, auto={"goes": "2026-12-29T14:05:00", "why": "", "later": False}),
         ["It goes by itself on Tuesday 29 December at about 14:05. Look it over below."], ["waits for your yes"]),
        (_card("ready", waiting=False, auto={"goes": "", "why": "3 went today.", "later": True}),
         ["It goes by itself, but not yet. 3 went today."], ["waits for your yes"]),
        (_card("ready", waiting=False, auto={"goes": "", "why": "You kept this one for yourself.", "later": False}),
         ["It waits for your yes. You kept this one for yourself."], ["by itself"]),
        (_card("ready", waiting=False), [], ["by itself", "waits for your yes"]),
        (_card("ready", waiting=False, stopped=True, auto={"goes": "", "why": "Applications are stopped.", "later": False}),
         ["Applications are stopped. Switch them back on"], ["waits for your yes"]),
        (_card("open"), ["Nothing is sent until you have looked it over and approved it."], ["by itself"]),
        (_card("open", waiting=False, auto={"goes": "", "why": "", "later": True}),
         ["Once it is filled in it goes by itself, unless something in it needs you."], ["Nothing is sent until"]),
        (_card("approved", by="auto", task={"id": "t1", "doing": "send"}), ["Goes by itself", "It is about to go by itself."], ["You approved"]),
        (_card("approved", by="auto"), ["the board isn't sending it"], ["You approved", "It is about to go"]),
        (_card("applied", by="auto", sent_at="2026-12-29T10:00:00", status="Applied"), ["Sent by itself on 2026-12-29."], []),
        (_card("applied", sent_at="2026-12-29T10:00:00", status="Applied"), ["Sent on 2026-12-29."], ["by itself"]),
        (_card("unconfirmed", by="auto", sent_at="2026-12-29T10:00:00"), ["It went by itself on 2026-12-29. The employer's site didn't"], []),
        (_card("unconfirmed", sent_at="2026-12-29T10:00:00"), ["didn't confirm it"], ["by itself"]),
        (_card("ready", waiting=False, by="auto", last="It has changed."), ["What became of Auto's last try: It has changed."], ["your last yes"]),
    ])
    def test_what_it_says_of_auto(self, card, says, never):
        (text,) = _application(f"await __open({card}); __out.push(__text());")
        assert all(words in text for words in says) and not [words for words in never if words in text], text

    def test_one_that_goes_today_says_the_time_alone(self):
        (text,) = _application("""
          const at = new Date(); at.setHours(23, 58, 0);
          __out.push(appWhen(at.toISOString()));
        """)
        assert text == "at about 23:58"

    def test_one_kept_back_at_the_top_of_the_card_is_withdrawn(self):
        goes = _card("ready", waiting=False, auto={"goes": "2026-12-29T14:00:00", "why": "", "later": False})
        kept = _card("ready", waiting=False, auto={"goes": "", "why": "You kept this one for yourself.", "later": False})
        posts, text, approve = _application(f"""
          await __open({goes});
          __answer = () => __json(200, {kept});
          await __button("Don't send this one").click();
          __out.push(__posts().map((p) => p[0]), __text(), Boolean(__button("Approve and send")));
        """)
        assert posts == ["withdraw"] and "It waits for your yes. You kept" in text and approve

    def test_switching_back_on_says_what_becomes_of_auto(self):
        for auto, said in (("true", True), ("false", False)):
            got = _application(f"""
              CAPS = {{ auto: {auto} }};
              appUi.stopped = true;
              __answer = () => __json(200, {{ stopped: false, on_its_way: false }});
              await pressStopSwitch();
              __out.push(__action.text);
            """)
            assert got[0].startswith("Applications are switched back on.") and ("Auto starts afresh" in got[0]) is said

    def test_the_same_job_on_another_row_is_tagged(self):
        got = _application("""
          const row = (over) => Object.assign(__job(), { sent_already: true }, over);
          __out.push([row({}), row({ application: "ready" }), row({ status_canonical: "Applied" }), row({ sent_already: false })].map(
            (j) => applicationTag(j).replace(/<[^>]*>/g, "").trim()));
        """)
        assert got == [["Sent already?", "✍ Waiting for your OK", "", ""]]

    @pytest.mark.parametrize("script", ["application.js", "answers.js", "auto.js", "ready.js"])
    def test_every_element_it_looks_up_is_on_the_page_before_it(self, script):
        js, page = (STATIC / script).read_text(encoding="utf-8"), (STATIC / "index.html").read_text(encoding="utf-8")
        assert set(re.findall(r'getElementById\("([^"]+)"\)', js)) <= _page_ids()
        assert page.index(f'src="{script}"') < page.index('src="app.js"')
        assert max(page.index(f'id="{i}"') for i in ("application-panel", "answers-modal", "auto-modal")) < page.index("<script")

    @pytest.mark.parametrize("script", ["answers.js", "auto.js", "ready.js"])
    def test_these_set_every_word_as_text(self, script):
        assert not re.search(r"innerHTML|insertAdjacentHTML|outerHTML", (STATIC / script).read_text(encoding="utf-8"))


# ── how much is kept ready, run under node ───────────────────────────────────

def _kept(**over) -> str:
    """What /api/ready answers, as a JS expression."""
    kept = {"limit": 5, "min_score": 4, "per_employer": 2, "lowest": 4, "places": None, **over}
    return json.dumps({"forms": kept["limit"] if kept["places"] is None else kept["places"], **kept})


def _ready(scenario: str, answer: str = "") -> list:
    """ready.js over application.js, with the Ready list open."""
    js = _js()
    return _application("""
      __answer = () => ANSWER;
      showReadyBar();
      await __settle();
    """.replace("ANSWER", answer or f"__json(200, {_kept()})") + scenario, """
      let view = "ready";
      render = () => showReadyBar();
      const __made = document.createElement;
      document.createElement = (tag) => Object.assign(__made(tag), {
        append(...parts) { for (const part of parts) this.appendChild(part); },
        focus() { document.activeElement = this; },
        querySelectorAll(tags) { return __flat(this).filter((n) => tags.split(", ").includes(n.tagName)); },
        querySelector(tag) { return __flat(this).find((n) => n.tagName === tag); },
      });
      appUi.stop.hidden = false;
      CAPS.packets = true;
    """ + _js_function("gated", js) + "\n" + _js_function("skipTagged", js) + "\n" + (STATIC / "ready.js").read_text(encoding="utf-8") + """
      const __in = () => __flat(readyUi.bar).filter((n) => n.tagName === "input");
      const __shown = () => readyUi.bar.textContent;
      const __press = (label) => __button(label, readyUi.bar).onclick();
      const __save = async () => { readyUi.form.onsubmit({ preventDefault() {} }); await __settle(); };
      const __sent = () => __asked.filter((a) => a.method === "POST").map((a) => a.body);
    """)


class TestHowMuchIsKeptReady:
    @pytest.mark.parametrize("kept,says", [
        (_kept(), "The daily run keeps up to 5 roles ready, scored 4.0 or more, at most 2 at one employer."),
        (_kept(limit=1, per_employer=None), "The daily run keeps up to 1 role ready, scored 4.0 or more."),
        (_kept(limit=None, min_score=4.25), "The daily run gets every role ready that scored 4.25 or more, at most 2 at one employer.")])
    def test_what_it_says(self, kept, says):
        assert _ready("__out.push(__shown(), readyUi.bar.hidden);", f"__json(200, {kept})") == [says + "Change", False]

    def test_it_is_there_on_the_ready_list_alone_and_asked_for_when_that_opens(self):
        assert _ready("""
          showReadyBar(); await __settle();
          const once = __asked.length;
          view = "table"; showReadyBar();
          const away = readyUi.bar.hidden;
          view = "ready"; showReadyBar(); await __settle();
          __out.push(once, away, __asked.length, readyUi.bar.hidden);
        """) == [1, True, 2, False]

    @pytest.mark.parametrize("answer", ['__json(403, { detail: "Not yours." })', "__json(504, null)"])
    def test_a_list_without_an_answer_does_without(self, answer):
        assert _ready("showReadyBar(); await __settle(); __out.push(readyUi.bar.hidden, __asked.length);", answer) == [True, 1]

    def test_no_limit_and_a_higher_score(self):
        sent, text, focus = _ready(f"""
          __press("Change");
          __in()[0].value = "";
          __in()[1].value = "4.2";
          __answer = () => __json(200, {_kept(limit=None, min_score=4.2)});
          document.activeElement = null;         // a browser's, once the form is switched off
          await __save();
          __out.push(__sent(), __shown(), document.activeElement.textContent);
        """)
        assert sent == [{"changes": {"limit": None, "min_score": 4.2}}] and focus == "Change"
        assert text == ("The daily run gets every role ready that scored 4.2 or more, at most 2 at one employer.Change"
                        "✓ Saved. The next daily run goes by it.")

    def test_what_was_typed_and_is_no_number_is_not_taken_for_no_limit(self):
        sent, text, off = _ready("""
          __press("Change");
          Object.assign(__in()[0], { value: "", validity: { badInput: true } });
          __answer = () => __json(409, { detail: "The most to keep ready is a whole number from 1 to 500." });
          await __save();
          __out.push(__sent(), __shown(), __in().some((n) => n.disabled));
        """)
        assert sent == [{"changes": {"limit": ""}}] and "Not saved. The most to keep ready is" in text and not off

    @pytest.mark.parametrize("holds,says", [
        (_kept(limit=9), "The daily run keeps up to 9 roles ready, scored 4.0 or more, at most 2 at one employer.Change✓ Saved."),
        (_kept(), "Not saved."), (None, "It isn't known whether that was saved.")])
    def test_an_answer_that_is_lost_is_asked_for_again(self, holds, says):
        [text] = _ready("""
          __press("Change");
          __in()[0].value = "9";
          __answer = (url, opts) => { if (HOLDS === null || (opts || {}).method === "POST") throw new TypeError("Failed to fetch"); return __json(200, HOLDS); };
          await __save();
          __out.push(__shown());
        """.replace("HOLDS", json.dumps(holds) if holds is None else holds))
        assert says in text and sum(words in text for words in ("✓ Saved.", "Not saved.", "It isn't known")) == 1

    def test_cancel_then_asks_what_the_board_has(self):
        """And the form stays for as long as the board doesn't say."""
        first, then, text, focus = _ready(f"""
          __press("Change");
          __in()[0].value = "9";
          __answer = () => {{ throw new TypeError("Failed to fetch"); }};
          await __save();
          showReadyBar();
          __out.push(!readyUi.bar.hidden);
          __press("Cancel"); await __settle();
          __out.push(!readyUi.bar.hidden && __in()[0].value === "9");
          __answer = () => __json(200, {_kept(limit=9)});
          __press("Cancel"); await __settle();
          __out.push(__shown(), document.activeElement.textContent);
        """)
        assert first and then and text == "The daily run keeps up to 9 roles ready, scored 4.0 or more, at most 2 at one employer.Change" and focus == "Change"

    def test_the_old_number_can_be_put_back_after_a_save_nobody_answered(self):
        """The board may hold the new one, so "no change" is a change."""
        assert _ready(f"""
          __press("Change");
          __in()[0].value = "";
          __answer = () => {{ throw new TypeError("Failed to fetch"); }};
          await __save();
          __in()[0].value = "5";
          __answer = () => __json(200, {_kept()});
          await __save();
          __out.push(__sent());
        """) == [[{"changes": {"limit": None}}, {"changes": {"limit": 5}}]]

    def test_the_servers_own_limit_is_not_taken_for_a_save_that_was_lost(self):
        kept = _kept(limit=12, forms=5)
        [text] = _ready(f"""
          __press("Change");
          __answer = (url, opts) => {{ if ((opts || {{}}).method === "POST") throw new TypeError("Failed to fetch"); return __json(200, {kept}); }};
          await __save();
          __out.push(__shown());
        """, f"__json(200, {kept})")
        assert "Not saved." in text and "✓ Saved" not in text

    def test_a_slow_save_leaves_the_keyboard_where_they_have_gone(self):
        assert _ready(f"""
          __press("Change");
          const search = document.createElement("input");
          __in()[0].value = "9";
          search.focus();
          await __save();
          const after = document.activeElement === search;
          __press("Change");
          search.focus();
          __in()[0].value = "0";
          __answer = () => __json(409, {{ detail: "No." }});
          await __save();
          __out.push(after, document.activeElement === search);
        """) == [True, True]

    def test_a_limit_that_is_only_the_servers_becomes_theirs(self):
        """Or the forms that wait would stay at 5 beside a limit of 12."""
        text, sent = _ready("""
          __press("Change");
          __out.push(__shown());
          await __save();
          __out.push(__sent());
        """, f"__json(200, {_kept(limit=12, forms=5)})")
        assert "up to 5 now and the same number once you save." in text and sent == [{"changes": {"limit": 12}}]

    def test_nothing_changed_sends_nothing_new(self):
        assert _ready("__press('Change'); await __save(); __out.push(__sent());") == [[{"changes": {}}]]

    def test_there_is_none_where_no_daily_run_gets_roles_ready(self):
        assert _ready("""
          CAPS.packets = false; __asked.length = 0;
          view = "table"; showReadyBar(); view = "ready"; showReadyBar(); await __settle();
          __out.push(readyUi.bar.hidden, __asked.length);
        """) == [True, 0]

    @pytest.mark.parametrize("lowest,score,step", [(4, 4, 0.1), (4, 4.2, 0.1), (3.75, 4, "any"), (4, 4.25, "any")])
    def test_a_round_score_can_be_chosen_whatever_the_lowest(self, lowest, score, step):
        assert _ready("__press('Change'); __out.push(__in()[1].step);", f"__json(200, {_kept(lowest=lowest, min_score=score)})") == [step]

    @pytest.mark.parametrize("auto", ["true", "false"])
    def test_what_a_higher_limit_means_is_said(self, auto):
        [text] = _ready(f"CAPS.auto = {auto}; __press('Change'); __out.push(__shown());")
        assert "on your key" in text and "about 2 hours" in text and "counting those you applied to" in text
        assert ("Auto sends only what is got ready" in text) == (auto == "true")

    def test_cancel_changes_nothing(self):
        assert _ready("""
          __press("Change");
          __in()[0].value = "9";
          __press("Cancel");
          const text = __shown();
          __press("Change");
          __out.push(text.startsWith("The daily run keeps up to 5"), __in()[0].value, __sent());
        """) == [True, "5", []]

    def test_opening_the_list_again_leaves_what_is_being_typed(self):
        assert _ready("""
          __press("Change");
          __in()[0].value = "9";
          view = "table"; showReadyBar(); view = "ready"; showReadyBar(); await __settle();
          __out.push(__in()[0].value, readyUi.bar.hidden);
        """) == ["9", False]

    def test_how_many_roles_a_score_lets_in(self):
        assert _ready("""
          const row = (score, over) => Object.assign(__job(), { score_value: score, area: "" }, over);
          JOBS = [row(4), row(4.2), row(4.6), row(null), row(4.6, { area: "On-site Chicago, IL" }), row(4.6, { skip_decided: true }),
                  row(4.6, { never_apply: true }), row(4.6, { sent_already: true }), row(4.6, { status_canonical: "Applied" })];
          __press("Change");
          const said = [];
          for (const score of ["4", "4.2", "4.3", "5"]) {
            __in()[1].value = score;
            readyUi.form.oninput();
            said.push(/\\d+ roles? you could still apply to scores? that much now/.exec(__shown())[0]);
          }
          __out.push(...said);
        """) == ["3 roles you could still apply to score that much now", "2 roles you could still apply to score that much now",
                 "1 role you could still apply to scores that much now", "0 roles you could still apply to score that much now"]

    @pytest.mark.parametrize("places,off,says", [(None, "false", "are counted on their own, up to the same number"),
                                                 (2, "false", "No more than 2 filled-in forms wait for your yes at once"), (None, "true", "")])
    def test_what_it_says_of_filled_in_forms(self, places, off, says):
        [text] = _ready(f"appUi.stop.hidden = {off}; __press('Change'); __out.push(__shown());", f"__json(200, {_kept(places=places)})")
        assert (says in text) if says else "illed-in form" not in text

    def test_the_button_is_there_wherever_the_daily_run_is(self):
        """Or a score nothing reaches could not be lowered again."""
        js = _js()
        assert "els.viewReady.hidden = !packets && !CAPS.packets && view !== \"ready\";" in js and "showReadyBar();" in _js_function("render", js)


# ── Auto's panel, run under node ─────────────────────────────────────────────

_AUTO = {
    "settings": {"on": True, "hold_minutes": 0, "per_day": 3, "per_week": 10, "min_score": 4.0, "hours": [9, 21], "ai_writing": False, "never": []},
    "clock": "14:05", "halted": "", "today": 2, "week": 6, "day_limit": 3, "hidden_check": True, "listed": ["Globex", "Initech"],
    "going": 0, "goes": [], "sent": [], "messages": True, "pushes": True, "prepares": True, "resume": True, "look": {"at": "2026-12-29T14:04:10-06:00", "wrong": ""}}


def _panel(settings=(), **over) -> str:
    """What GET /api/auto answers, as a JS expression."""
    return json.dumps({**_AUTO, "settings": {**_AUTO["settings"], **dict(settings)}, **over})


def _auto(scenario: str, page: str = "") -> list:
    """auto.js over application.js, with what a form of its own needs of the page."""
    return _application("""
      __answer = () => __json(200, PAGE);
      await openAuto();
    """.replace("PAGE", page or _panel()) + scenario, """
      const __made = document.createElement;
      document.createElement = (tag) => Object.assign(__made(tag), {
        append(...parts) { for (const part of parts) this.appendChild(part); },
        focus() { document.activeElement = this; },
        querySelectorAll(tags) { return __flat(this).filter((n) => tags.split(", ").includes(n.tagName)); },
        querySelector() { return __flat(this).find((n) => n.tagName === "button" && n.className === "primary"); },
      });
      document.addEventListener = () => {};
      for (const id of ["auto-title", "auto-btn"]) document.getElementById(id).focus = () => {};
      document.getElementById("auto-modal").hidden = true;
    """ + (STATIC / "auto.js").read_text(encoding="utf-8") + """
      const __in = (tag) => __flat(autoUi.body).filter((n) => n.tagName === tag);
      const __shown = () => autoUi.body.textContent;
      const __type = (n, value) => { __in("input")[n].value = value; autoUi.form.oninput(); };
      const __save = async () => { autoUi.form.onsubmit({ preventDefault() {} }); await __settle(); };
      const __sent = () => __asked.filter((a) => a.method === "POST").map((a) => a.body);
    """)


class TestAutosPanel:
    def test_what_it_says_when_all_is_well(self):
        text, values, button = _auto("""
          __out.push(__shown(), [...__in("input"), ...__in("textarea")].map((n) => (n.type === "checkbox" ? n.checked : n.value)), autoUi.btn.textContent);
        """)
        assert values == [True, "0", "3", "10", "4", "9", "21", False, ""] and button == "Auto: on"
        for words in ("the board's clock says 14:05", "Never sent to: Globex, Initech.", "Today 2 of 3. Last 7 days 6 of 10.",
                      "None is ready to go by itself.", "It sends only while this board is running."):
            assert words in text
        for words in ("out of sight", "Discord", "Push", "It is waiting", "last look", "allow no more", "Sent by itself in the last"):
            assert words not in text

    @pytest.mark.parametrize("page,says", [
        (_panel(hidden_check=False), "Most forms check for bots out of sight"), (_panel(messages=False), "No Discord message is set up"),
        (_panel(pushes=False), "Press Push"), (_panel(halted="3 went today."), "It is waiting. 3 went today."),
        (_panel({"on": False}, halted="Applications are stopped."), "Applications are stopped."),
        (_panel(look={"at": "2026-12-29T14:04:10-06:00", "wrong": "The form filler isn't running."}),
         "It couldn't send at its last look (14:04). The form filler isn't running."),
        (_panel({"per_day": 9}, day_limit=5), "Your search settings allow no more than 5 in a day."), (_panel(going=1), "One is ready and goes by itself."),
        (_panel(going=2), "2 are ready and go by themselves."), (_panel(listed=[]), "Never sent to: nobody yet."),
        (_panel(prepares=False), "Your search settings leave filling in forms to you"), (_panel(resume=False), "Your own résumé wasn't found"),
        (_panel(goes=[{"company": "Acme", "role": "Analyst", "ref": "aaaa"}]), "Ready to go by itselfAcme · Analyst")])
    def test_each_warning_is_there_when_it_is_so(self, page, says):
        assert says in _auto("__out.push(__shown());", page)[0] and says not in _auto("__out.push(__shown());")[0]

    def test_what_went_wrong_at_a_look_is_nothing_once_it_is_off(self):
        page = _panel({"on": False}, look={"at": "2026-12-29T14:04:10-06:00", "wrong": "The form filler isn't running."})
        assert "last look" not in _auto("__out.push(__shown());", page)[0]

    def test_a_save_sends_what_was_changed_and_nothing_else(self):
        sent, text, dirty = _auto(f"""
          __type(1, "30");
          __in("textarea")[0].value = "Hooli\\n\\n Vandelay ";
          __answer = () => __json(200, {_panel({"hold_minutes": 30, "on": False})});
          await __save();
          __out.push(__sent(), autoUi.btn.textContent + __shown(), Boolean(autoUi.form.dirty));
        """)
        assert sent == [{"changes": {"hold_minutes": 30, "never": ["Hooli", "Vandelay"]}}]
        assert text.startswith("Auto: off") and "✓ Saved" in text and dirty is False

    def test_an_empty_number_is_refused_by_the_server_not_taken_for_0(self):
        sent, text, off, dirty = _auto("""
          __type(2, " ");
          __answer = () => __json(409, { detail: "Most in a day takes a number from 0 to 50." });
          await __save();
          __out.push(__sent(), __shown(), __in("input").some((n) => n.disabled), autoUi.form.dirty);
        """)
        assert sent == [{"changes": {"per_day": None}}] and "Not saved. Most in a day takes a number" in text and not off and dirty

    @pytest.mark.parametrize("held,says,button", [
        (_panel({"on": False}), "✓ Saved", "Auto: off"), (_panel(), "Not saved. ", "Auto: on"),
        ("null", "It isn't known whether that was saved.", "Auto: on")])
    @pytest.mark.parametrize("lost", ['{ throw new TypeError("Failed to fetch"); }', '{ return __json(504, null); }'])
    def test_a_save_whose_answer_is_lost_says_what_the_board_holds(self, lost, held, says, button):
        """`held` is what it answers when it is asked, null for nothing at all."""
        text, shown = _auto("""
          __in("input")[0].checked = false;
          autoUi.form.oninput();
          const lost = () => LOST, held = HELD;
          let asked = 0;
          __answer = () => (asked++ && held ? __json(200, held) : lost());
          await __save();
          __out.push(__shown(), autoUi.btn.textContent);
        """.replace("LOST", lost).replace("HELD", held))
        assert says in text and shown == button
        assert sum(words in text for words in ("✓ Saved", "Not saved. ", "It isn't known whether")) == 1

    def test_a_name_another_window_added_is_kept(self):
        """And one it took off stays off."""
        [body] = _auto(f"""
          __answer = () => __json(200, {_panel({"never": ["Initech", "Hooli"]})});
          __in("textarea")[0].value = "Initech\\nVandelay";
          await __save();
          __out.push(__sent());
        """, _panel({"never": ["Initech", "Umbrella"]}))[0]
        assert body == {"changes": {"never": ["Initech", "Hooli", "Vandelay"]}}

    def test_a_late_answer_is_not_drawn_over_what_is_typed(self):
        assert _auto(f"""
          closeAuto();
          const late = [];
          __answer = () => new Promise((done) => late.push(done));
          openAuto(); await __settle(); closeAuto(); openAuto(); await __settle();
          late[1](__json(200, {_panel()})); await __settle();
          __type(1, "45");
          late[0](__json(200, {_panel()})); await __settle();
          __out.push(late.length, __in("input")[1].value, autoUi.form.dirty);
        """) == [2, "45", True]

    @pytest.mark.parametrize("answer,says", [(f"__json(200, {_panel()})", "Auto: saved."), ('__json(409, { detail: "No." })', "Auto: Not saved. No.")])
    def test_closing_while_it_saves_asks_nothing_and_says_how_it_ended(self, answer, says):
        assert _auto("""
          const said = [];
          showAction = (text) => said.push(text);
          __type(1, "45");
          let done;
          __answer = () => new Promise((resolve) => { done = resolve; });
          await __save();
          __out.push(closeAuto(), __confirms.length);
          done(ANSWER);
          await __settle();
          __out.push(said);
        """.replace("ANSWER", answer)) == [True, 0, [says]]

    @pytest.mark.parametrize("typed", [False, True])
    def test_opened_again_while_it_saves_it_shows_what_was_saved(self, typed):
        """Unless something new is being typed there."""
        before, after, button, said = _auto(f"""
          const said = [];
          showAction = (text) => said.push(text);
          __in("input")[0].checked = true;
          autoUi.form.oninput();
          let done;
          __answer = (url, o) => (o && o.method === "POST" ? new Promise((resolve) => {{ done = resolve; }}) : __json(200, {_panel({"on": False})}));
          await __save();
          closeAuto();
          await openAuto(); await __settle();
          const shown = () => [__in("input")[0].checked, __in("input")[1].value];
          if ({json.dumps(typed)}) __type(1, "45");
          __out.push(shown());
          done(__json(200, {_panel()}));
          await __settle();
          __out.push(shown(), autoUi.btn.textContent, said);
        """, _panel({"on": False}))
        assert button == "Auto: on" and said == ["Auto: saved."]
        assert (before, after) == (([False, "45"], [False, "45"]) if typed else ([False, "0"], [True, "0"]))

    def test_so_it_does_when_it_was_only_just_opening(self):
        """Its own reading is older than the save, and waits for the list to load."""
        page = _panel(sent=[{"company": "Acme", "role": "Analyst", "ref": "aaaa", "state": "applied", "at": "2026-12-29T14:00:00"}])
        off = page.replace('"on": true', '"on": false')
        assert off != page and _auto(f"""
          let listed, saved;
          reloadRows = () => new Promise((resolve) => {{ listed = resolve; }});
          __in("input")[0].checked = false;
          autoUi.form.oninput();
          __answer = (url, o) => (o && o.method === "POST" ? new Promise((resolve) => {{ saved = resolve; }}) : __json(200, {page}));
          await __save();
          closeAuto();
          const opened = openAuto(); await __settle();
          __out.push(autoUi.form === null);
          saved(__json(200, {off})); await __settle();
          listed(); await opened; await __settle();
          __out.push(__in("input")[0].checked, autoUi.btn.textContent);
        """) == [True, False, "Auto: off"]

    def test_a_name_typed_twice_is_saved_once_and_said_to_be(self):
        text, held = _auto(f"""
          let held = ["Initech"];
          __answer = (url, o) => {{
            const page = {_panel()};
            if (o && o.method === "POST") {{ held = [...new Set(JSON.parse(o.body).changes.never)]; throw new TypeError("Failed to fetch"); }}
            page.settings.never = held;
            return __json(200, page);
          }};
          __in("textarea")[0].value = "Initech\\nGlobex\\nGlobex";
          autoUi.form.oninput();
          await __save();
          __out.push(__shown(), held);
        """, _panel({"never": ["Initech"]}))
        assert held == ["Initech", "Globex"] and "✓ Saved" in text and "Not saved." not in text

    def test_nothing_can_be_typed_while_it_saves(self):
        assert _auto("""
          __answer = () => new Promise(() => {});
          await __save();
          __out.push([...__in("input"), ...__in("textarea"), ...__in("button")].every((n) => n.disabled));
        """) == [True]

    def test_closing_asks_about_what_is_not_saved(self):
        assert _auto("""
          __confirmAnswer = false;
          __type(1, "5");
          __out.push(closeAuto(), autoUi.modal.hidden, __confirms.length);
          __confirmAnswer = true;
          __out.push(closeAuto(), autoUi.modal.hidden);
          await openAuto();
          __out.push(closeAuto(), __confirms.length);
        """) == [False, False, 1, True, True, True, 2]

    def test_what_it_sent_opens_its_role(self):
        sent = [{"company": "Acme", "role": "Analyst", "ref": "aaaa", "state": "applied", "at": "2026-12-29T10:15:00-06:00"},
                {"company": "Hooli", "role": "Analyst", "ref": "bbbb", "state": "unconfirmed", "at": "2026-12-28T10:15:00-06:00"}]
        labels, text, opened, shut = _auto("""
          JOBS = [];                             // as it was before the first one went
          __nextJobs = [{ ...__job(), application_ref: "aaaa" }];
          autoUi.modal.hidden = true;
          await openAuto();
          const opened = [];
          openRoleAndCard = (job) => opened.push(job.application_ref);
          const [open] = __in("button").filter((n) => n.textContent.startsWith("Acme"));
          __out.push(__in("button").map((n) => n.textContent), __shown());
          await open.click();
          __out.push(opened, autoUi.modal.hidden);
        """, _panel(sent=sent))
        assert labels == ["Save", "Acme · Analyst 2026-12-29 10:15"] and "Hooli · Analyst 2026-12-28 10:15 (not confirmed)" in text
        assert opened == ["aaaa"] and shut is True

    def test_markup_in_a_name_is_text(self):
        """The stub throws on innerHTML."""
        bad = "<img src=x onerror=alert(1)>"
        page = _panel({"never": [bad]}, listed=[bad], halted=bad, sent=[{"company": bad, "role": bad, "ref": "a", "state": "applied", "at": ""}])
        assert _auto("__out.push(__shown());", page)[0].count(bad) == 4

    def test_settings_that_cannot_be_read_are_said(self):
        assert _auto("""
          closeAuto();
          __answer = () => __json(409, { detail: "Auto's settings can't be read." });
          await openAuto();
          __out.push(__shown(), __in("form").length);
        """) == ["Auto's settings can't be read.", 0]

    def test_the_button_is_where_applications_are(self):
        got = _auto("""
          for (const application of [undefined, { available: false, limits: ["no_forms"] }, { available: false, limits: [] }]) {
            CAPS = { features: { application }, auto: false };
            applyApplicationFeature();
            applyAutoFeature();
            __out.push([autoUi.btn.hidden, autoUi.btn.textContent]);
          }
        """)
        assert got == [[True, "Auto: off"], [True, "Auto: off"], [False, "Auto: off"]]
        assert "applyApplicationFeature();\n  applyAutoFeature();" in _js()

    def test_a_code_wanted_meanwhile_is_said_over_it(self):
        assert _auto("""
          JOBS = [{ ...__job(), application: "code" }];
          showCodeWanted();
          const opened = [];
          openRoleAndCard = (job) => opened.push(job.num);
          __out.push(appUi.codeInAuto.hidden);
          appUi.codeInAuto.onclick();
          __out.push(autoUi.modal.hidden, opened);
        """) == [False, True, [7]]

    def test_the_page_sends_only_settings_there_are(self):
        from pipeline import applications
        js = (STATIC / "auto.js").read_text(encoding="utf-8")
        named = set(re.findall(r"^  reads\.(\w+) =", js, re.M)) | set(re.findall(r'\["(\w+)", "[A-Z]', js))
        assert named == set(applications._SETTINGS) - {*applications.STAMPS}


# ── "Open posting", run under node (#256) ────────────────────────────────────

# What openReport touches besides the link, as no-ops.
_POSTING_DOM = """
const els = {
  reportLink: {}, reportStatus: {}, reportPane: {}, reportBody: { querySelectorAll: () => [] },
};
const STATES = ["Evaluated"];
let selectedNum = null, selectedJob = null, reportBodyShown = 0;
const resetSkillPanel = () => {}, resetKit = () => {}, resetPrep = () => {}, resetApplication = () => {};
const kitFeature = () => null, kitBlocked = () => false;
const render = () => {}, loadPrepFor = () => {};
"""


def _posting_link(job: dict, report_names: str | None = None) -> str | None:
    """What "Open posting" opens once `job` is open, or None when it is hidden.
    Its report comes with the posting its header names (None: it names none)."""
    js = _js()
    funcs = "\n".join(_js_function(n, js) for n in (
        "openReport", "showPostingLink", "showReportBody", "linksOpenAside"))
    headers = {server.POSTING_URL_HEADER: report_names} if report_names else {}
    (href,) = _run_node(_POSTING_DOM + funcs, f"""
      globalThis.view = "table";
      globalThis.fetch = async () => new Response("<p>See https://pay.example/x</p>",
                                                  {{ headers: {json.dumps(headers)} }});
      await openReport({json.dumps({"report_num": "001"} | job)});
      __out.push(els.reportLink.hidden ? null : els.reportLink.href);
    """)
    return href


class TestOpenPosting:
    def test_it_opens_the_rows_posting_whatever_its_notes_or_report_name(self):
        assert _posting_link({"posting_url": "https://a/new", "notes": "https://a/old — APPLY"},
                             "https://a/report") == "https://a/new"

    def test_a_row_with_none_takes_the_one_its_report_names(self):
        assert _posting_link({"posting_url": "", "notes": "APPLY"}, "https://a/report") == "https://a/report"

    def test_else_it_is_not_offered(self):
        """Not with a URL the page finds in Notes, nor one in the report's text,
        nor as a link to "#", which opened the board again in a new tab."""
        assert _posting_link({"posting_url": "", "notes": "https://a/old — APPLY"}) is None

    def test_the_page_matches_no_url_out_of_text(self):
        """The rules for that are the server's: data.extract_url for Notes and
        report_header_url for a report. A copy here is how #256 happened."""
        assert "https?:" not in _js()
