"""The page's half of a hosted board's mode: what /api/capabilities says to hide
must reach the element meant, stay hidden whatever else the page re-renders, and
the Add-Job form must send what the server reads. There is no JS harness here,
so these read app.js, index.html and styles.css as text — each guard holds a
name that two files must agree on and nothing else checks."""

import re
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
        and answers a click with a 403."""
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
