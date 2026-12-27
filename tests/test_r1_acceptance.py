"""Cross-milestone R1 black-box acceptance tests for Missoula Pro-Am Manager."""
from __future__ import annotations

import pathlib
import re
from html.parser import HTMLParser

import jinja2.nodes
import pytest

from tests.conftest import (
    make_college_competitor,
    make_event,
    make_event_result,
    make_heat,
    make_pro_competitor,
    make_team,
    make_tournament,
)

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
TEMPLATES_DIR = PROJECT_ROOT / "templates"
STATIC_DIR = PROJECT_ROOT / "static"

_INLINE_EVENT_ATTR_RE = re.compile(r"^on(?:click|error|change|submit|load)$", re.I)
_POST_FORM_RE = re.compile(
    r"<form\b[^>]*method\s*=\s*['\"]?post\b[^>]*>(.*?)</form>",
    re.I | re.S,
)
_SCRIPT_BLOCK_RE = re.compile(r"<script\b[^>]*>.*?</script>", re.I | re.S)


class _TagAttrScanner(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.inline_attrs: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, _ in attrs:
            if _INLINE_EVENT_ATTR_RE.match(name):
                self.inline_attrs.append((tag, name))


class _SidebarLinkExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._sidebar_tag: str | None = None
        self._sidebar_depth = 0
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if self._sidebar_depth == 0 and attr_map.get("id") == "appSidebar":
            self._sidebar_tag = tag
            self._sidebar_depth = 1
        elif self._sidebar_depth > 0:
            if tag == self._sidebar_tag:
                self._sidebar_depth += 1
            if tag == "a":
                href = attr_map.get("href")
                if href and href.startswith("/") and not href.startswith("//"):
                    self.hrefs.append(href)

    def handle_endtag(self, tag: str) -> None:
        if self._sidebar_depth > 0 and tag == self._sidebar_tag:
            self._sidebar_depth -= 1
            if self._sidebar_depth == 0:
                self._sidebar_tag = None


def _has_nested_extra_js(node: jinja2.nodes.Node, parent_blocks: tuple[str, ...]) -> bool:
    if isinstance(node, jinja2.nodes.Block):
        if node.name == "extra_js" and parent_blocks:
            return True
        parent_blocks = (*parent_blocks, node.name)
    return any(_has_nested_extra_js(child, parent_blocks) for child in node.iter_child_nodes())


def test_every_post_form_across_templates_includes_csrf_token():
    missing: list[str] = []
    for path in sorted(TEMPLATES_DIR.rglob("*.html")):
        text = path.read_text(encoding="utf-8")
        for match in _POST_FORM_RE.finditer(text):
            if "csrf_token" not in match.group(1):
                snippet = " ".join(match.group(0).split())[:90]
                missing.append(f"{path.relative_to(PROJECT_ROOT)}: {snippet}")
    assert missing == [], f"POST forms missing csrf_token: {missing}"


def test_zero_inline_csp_event_attributes_in_templates_and_static():
    violations: list[str] = []
    for path in sorted(TEMPLATES_DIR.rglob("*.html")):
        stripped = _SCRIPT_BLOCK_RE.sub("", path.read_text(encoding="utf-8"))
        scanner = _TagAttrScanner()
        scanner.feed(stripped)
        for tag, attr in scanner.inline_attrs:
            violations.append(f"{path.relative_to(PROJECT_ROOT)} <{tag} {attr}=...>")

    html_attr_in_js_re = re.compile(
        r"<[a-zA-Z][^>]*\bon(?:click|error|change|submit|load)\s*=",
        re.I,
    )
    for path in sorted(STATIC_DIR.rglob("*.js")):
        if "vendor" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if html_attr_in_js_re.search(text):
            violations.append(str(path.relative_to(PROJECT_ROOT)))

    assert violations == [], f"Inline CSP-blocked event handlers found: {violations}"


def test_zero_nested_extra_js_blocks_across_templates(app):
    nested: list[str] = []
    for path in sorted(TEMPLATES_DIR.rglob("*.html")):
        ast = app.jinja_env.parse(path.read_text(encoding="utf-8"))
        if _has_nested_extra_js(ast, ()):
            nested.append(str(path.relative_to(PROJECT_ROOT)))
    assert nested == [], f"Templates with nested extra_js block: {nested}"


def test_zero_duplicate_confirm_listeners_across_templates_and_single_authority():
    duplicate_templates: list[str] = []
    for path in sorted(TEMPLATES_DIR.rglob("*.html")):
        if path.name == "base.html":
            continue
        text = path.read_text(encoding="utf-8")
        if "form[data-confirm]" in text or "data-confirm" in text and "window.confirm(" in text:
            duplicate_templates.append(str(path.relative_to(PROJECT_ROOT)))
    assert duplicate_templates == []

    csp_handlers = (STATIC_DIR / "js" / "csp_handlers.js").read_text(encoding="utf-8")
    assert "getElementById('confirmModal')" in csp_handlers

    base_html = (TEMPLATES_DIR / "base.html").read_text(encoding="utf-8")
    assert "requestSubmit" in base_html
    assert base_html.index("js/onboarding.js") < base_html.index("{% block extra_js %}")
    assert "defer" not in base_html.splitlines()[
        next(
            idx
            for idx, line in enumerate(base_html.splitlines())
            if "js/onboarding.js" in line
        )
    ]


@pytest.mark.parametrize(
    ("role", "entry_path"),
    [
        ("scorer", "/scheduling/{tid}/events"),
        ("registrar", "/registration/{tid}/college"),
    ],
)
def test_scorer_and_registrar_sidebar_links_all_succeed_without_403(
    app, db_session, role, entry_path
):
    from models.user import User

    user = User(username=f"r1_accept_{role}", role=role)
    user.set_password("pw123")
    db_session.add(user)
    db_session.flush()

    tournament = make_tournament(db_session, name="R1 Accept Tourney", status="college_active")
    team = make_team(db_session, tournament)
    comp = make_college_competitor(db_session, tournament, team, "Alice R1")
    pro = make_pro_competitor(db_session, tournament, "Bob R1")
    event = make_event(db_session, tournament, "Underhand", event_type="pro")
    make_heat(db_session, event, competitors=[pro.id])
    make_event_result(db_session, event, pro, result_value=32.5, status="completed")
    make_event(db_session, tournament, "College Chop", event_type="college")
    assert comp.id is not None

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user.id)

    resp = client.get(entry_path.format(tid=tournament.id))
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert 'id="appSidebar"' in body

    extractor = _SidebarLinkExtractor()
    extractor.feed(body)
    assert extractor.hrefs, f"Expected sidebar links for role={role}"

    forbidden: list[tuple[str, int]] = []
    for href in dict.fromkeys(extractor.hrefs):
        link_resp = client.get(href, follow_redirects=False)
        if link_resp.status_code >= 400:
            forbidden.append((href, link_resp.status_code))
    assert forbidden == [], f"Sidebar exposed failing links for {role}: {forbidden}"


def test_handicap_formula_consistency_copy_and_scoring_engine(app, db_session):
    assign_html = (TEMPLATES_DIR / "scheduling" / "assign_marks.html").read_text(encoding="utf-8")
    enter_html = (TEMPLATES_DIR / "scoring" / "enter_heat.html").read_text(encoding="utf-8")
    mark_svc = (PROJECT_ROOT / "services" / "mark_assignment.py").read_text(encoding="utf-8")

    assert "raw time" not in assign_html.lower() or "start mark" in assign_html.lower()
    assert "raw time &minus; start mark" not in assign_html
    assert "raw time - start mark" not in assign_html
    assert "subtracted from the competitor's raw time" not in mark_svc
    assert "raw cutting duration + start mark" in assign_html
    assert "adds the reviewed start mark" in enter_html

    from services.scoring_engine import calculate_positions

    tournament = make_tournament(db_session, name="Handicap Consistency", status="pro_active")
    event = make_event(
        db_session,
        tournament,
        "Handicap Underhand",
        event_type="pro",
        scoring_type="time",
        scoring_order="lowest_wins",
        is_handicap=True,
    )
    slow_starter = make_pro_competitor(db_session, tournament, "Slow Starter")
    fast_chopper = make_pro_competitor(db_session, tournament, "Fast Chopper")

    r1 = make_event_result(
        db_session,
        event,
        slow_starter,
        result_value=60.0,
        handicap_factor=3.0,
        status="completed",
    )
    r2 = make_event_result(
        db_session,
        event,
        fast_chopper,
        result_value=29.0,
        handicap_factor=33.0,
        status="completed",
    )
    calculate_positions(event)
    # 29.0 + 33.0 = 62.0 beats 60.0 + 3.0 = 63.0 under common-count addition.
    assert r2.final_position == 1
    assert r1.final_position == 2
