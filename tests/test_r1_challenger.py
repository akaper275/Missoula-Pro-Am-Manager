"""Empirical Gate 2 Challenger regression tests for Requirement R1."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import uuid
from html.parser import HTMLParser
from pathlib import Path

import pytest

from models import CompetitorExternalIdentity, WoodConfig
from models.user import User
from services.shadow_context import _NAMESPACED_RE
from tests.conftest import (
    make_college_competitor,
    make_event,
    make_event_result,
    make_heat,
    make_pro_competitor,
    make_team,
    make_tournament,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class _SidebarHrefParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_sidebar = False
        self._depth = 0
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        d = dict(attrs)
        if not self._in_sidebar and tag == 'nav' and d.get('id') == 'appSidebar':
            self._in_sidebar = True
            self._depth = 1
            return
        if self._in_sidebar:
            if tag == 'nav':
                self._depth += 1
            if tag == 'a':
                href = d.get('href')
                if href and href.startswith('/') and not href.startswith('//'):
                    self.hrefs.append(href)

    def handle_endtag(self, tag: str) -> None:
        if self._in_sidebar and tag == 'nav':
            self._depth -= 1
            if self._depth <= 0:
                self._in_sidebar = False


class _InlineScriptTagParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.inline_script_attrs: list[dict[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == 'script':
            d = dict(attrs)
            if 'src' not in d:
                self.inline_script_attrs.append(d)


def _login_user(client, user: User) -> None:
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)


def _seed_tournament_with_users(db_session):
    users = {}
    for role in (User.ROLE_ADMIN, User.ROLE_SCORER, User.ROLE_REGISTRAR, User.ROLE_SPECTATOR):
        uname = f'challenger_{role}'
        u = User.query.filter_by(username=uname).first()
        if not u:
            u = User(username=uname, role=role)
            u.set_password('pw123456!')
            db_session.add(u)
        users[role] = u
    db_session.flush()

    suffix = uuid.uuid4().hex[:8]
    tournament = make_tournament(db_session, name=f'Challenger Open {suffix}', status='pro_active')
    team = make_team(db_session, tournament, code=f'UM-{suffix}', school='Montana')
    c_comp = make_college_competitor(db_session, tournament, team, 'Alice College')
    p_comp = make_pro_competitor(db_session, tournament, 'Bob Pro')
    ev_col = make_event(
        db_session,
        tournament,
        name='Single Buck',
        event_type='college',
        stand_type='saw_hand',
    )
    ev_pro = make_event(
        db_session,
        tournament,
        name='Underhand',
        event_type='pro',
        stand_type='underhand',
        is_handicap=True,
    )
    ev_pro.handicap_authority_mode = 'shadow'
    make_heat(db_session, ev_col, heat_number=1, competitors=[c_comp.id])
    make_heat(db_session, ev_pro, heat_number=1, competitors=[p_comp.id])
    make_event_result(db_session, ev_pro, p_comp)
    db_session.add(
        WoodConfig(
            tournament_id=tournament.id,
            config_key='block_underhand_pro_M',
            species='White Pine',
            size_value=13.0,
            size_unit='in',
        )
    )
    db_session.add(
        CompetitorExternalIdentity(
            competitor_uid=p_comp.uid,
            namespace='strathmark',
            external_id=f'strathmark:athlete:challenger-bob-{suffix}',
            status='reviewed',
            reviewed_by_id=users[User.ROLE_ADMIN].id,
        )
    )
    db_session.flush()
    return tournament, ev_pro, users


def test_scorer_sidebar_all_links_succeed_following_redirects(app, db_session):
    tournament, _ev_pro, users = _seed_tournament_with_users(db_session)
    client = app.test_client()
    _login_user(client, users[User.ROLE_SCORER])

    entry = client.get(f'/scheduling/{tournament.id}/events')
    assert entry.status_code == 200
    parser = _SidebarHrefParser()
    parser.feed(entry.get_data(as_text=True))
    assert parser.hrefs

    failures = []
    for href in dict.fromkeys(parser.hrefs):
        resp = client.get(href, follow_redirects=True)
        if resp.status_code >= 400:
            failures.append((href, resp.status_code))
    assert failures == [], f'Scorer sidebar links failed: {failures}'


def test_registrar_sidebar_all_links_succeed_following_redirects(app, db_session):
    """Registrar must not be shown sidebar links that return 403 directly or after redirect."""
    tournament, _ev_pro, users = _seed_tournament_with_users(db_session)
    client = app.test_client()
    _login_user(client, users[User.ROLE_REGISTRAR])

    entry = client.get(f'/registration/{tournament.id}/college')
    assert entry.status_code == 200
    parser = _SidebarHrefParser()
    parser.feed(entry.get_data(as_text=True))
    assert parser.hrefs

    failures = []
    for href in dict.fromkeys(parser.hrefs):
        direct = client.get(href, follow_redirects=False)
        followed = client.get(href, follow_redirects=True)
        if direct.status_code >= 400 or followed.status_code >= 400:
            failures.append((href, direct.status_code, followed.status_code))
    assert failures == [], f'Registrar sidebar links failed: {failures}'


def test_error_pages_inject_csp_nonce_on_inline_scripts(app, db_session):
    """403/404 responses emit nonce-based script-src CSP and must nonce inline <script> tags."""
    tournament, _ev_pro, users = _seed_tournament_with_users(db_session)

    # 404 page
    r404 = app.test_client().get('/challenger-nonexistent-route')
    assert r404.status_code == 404
    csp404 = r404.headers.get('Content-Security-Policy', '')
    nonce_match = re.search(r"'nonce-([^']+)'", csp404)
    assert nonce_match is not None
    expected_nonce = nonce_match.group(1)

    p404 = _InlineScriptTagParser()
    p404.feed(r404.get_data(as_text=True))
    assert p404.inline_script_attrs
    missing_404 = [a for a in p404.inline_script_attrs if a.get('nonce') != expected_nonce]
    assert missing_404 == [], f'404 inline scripts lack matching CSP nonce: {missing_404}'

    # 403 page
    c403 = app.test_client()
    _login_user(c403, users[User.ROLE_SPECTATOR])
    r403 = c403.get(f'/tournament/{tournament.id}')
    assert r403.status_code == 403
    csp403 = r403.headers.get('Content-Security-Policy', '')
    nonce403 = re.search(r"'nonce-([^']+)'", csp403).group(1)
    p403 = _InlineScriptTagParser()
    p403.feed(r403.get_data(as_text=True))
    missing_403 = [a for a in p403.inline_script_attrs if a.get('nonce') != nonce403]
    assert missing_403 == [], f'403 inline scripts lack matching CSP nonce: {missing_403}'


def test_csp_nonce_on_all_legitimate_scripts_and_never_on_injected_scripts(app, db_session):
    """Legitimate inline/external <script> tags carry csp_nonce(); injected <script> tags never do."""
    from flask import render_template_string
    from markupsafe import Markup

    tournament, _ev_pro, users = _seed_tournament_with_users(db_session)
    client = app.test_client()
    _login_user(client, users[User.ROLE_ADMIN])

    # 1. Verify both inline and external <script> tags on an HTML page carry matching nonce.
    resp = client.get(f'/tournament/{tournament.id}')
    assert resp.status_code == 200
    csp = resp.headers.get('Content-Security-Policy', '')
    nonce_match = re.search(r"'nonce-([^']+)'", csp)
    assert nonce_match is not None
    expected_nonce = nonce_match.group(1)

    class _AllScriptParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.scripts: list[dict[str, str | None]] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag == 'script':
                self.scripts.append(dict(attrs))

    parser = _AllScriptParser()
    parser.feed(resp.get_data(as_text=True))
    assert parser.scripts
    assert any('src' in s for s in parser.scripts)
    assert any('src' not in s for s in parser.scripts)
    bad = [s for s in parser.scripts if s.get('nonce') != expected_nonce]
    assert bad == [], f'Scripts missing matching CSP nonce: {bad}'

    # 2. Escaped template variable containing <script> must stay escaped without a nonce.
    anon_client = app.test_client()
    with anon_client.session_transaction() as sess:
        sess['_flashes'] = [('info', '<script>alert("xss")</script>')]
    login_resp = anon_client.get('/auth/login')
    assert login_resp.status_code == 200
    login_html = login_resp.get_data(as_text=True)
    assert '&lt;script&gt;alert(' in login_html
    assert '<script nonce=' not in login_html.split('alert(')[0][-40:]

    # 3. Simulated raw Markup injection in a template variable must NEVER receive a nonce.
    with app.test_request_context('/_test_csp_injection_probe'):
        app.preprocess_request()
        injected = Markup('<script>window.__injected = true;</script>')
        rendered = render_template_string(
            '<script nonce="{{ csp_nonce() }}">var ok = 1;</script>{{ payload }}',
            payload=injected,
        )
        probe_resp = app.process_response(app.make_response(rendered))
        probe_csp = probe_resp.headers.get('Content-Security-Policy', '')
        probe_nonce = re.search(r"'nonce-([^']+)'", probe_csp).group(1)

        probe_parser = _AllScriptParser()
        probe_parser.feed(probe_resp.get_data(as_text=True))
        assert len(probe_parser.scripts) == 2
        assert probe_parser.scripts[0].get('nonce') == probe_nonce
        assert 'nonce' not in probe_parser.scripts[1]


def test_base_html_confirm_stops_immediate_propagation_before_data_loading():
    """Form-level [data-confirm] must call stopImmediatePropagation() so [data-loading] does not lock buttons pre-confirm."""
    base_html = (REPO_ROOT / 'templates' / 'base.html').read_text(encoding='utf-8')
    form_listener_match = re.search(
        r"// Form-level data-confirm[\s\S]*?showConfirmModal\(",
        base_html,
    )
    assert form_listener_match is not None
    assert 'stopImmediatePropagation()' in form_listener_match.group(0)


def test_offline_queue_non_https_sha256_differential_against_python_hashlib():
    node = shutil.which('node')
    if not node:
        pytest.skip('node not installed')

    js_path = REPO_ROOT / 'static' / 'js' / 'offline_queue_shared.js'
    vectors = [
        '',
        'abc',
        '\x00\x01\x7f',
        'x' * 55,
        'x' * 56,
        'x' * 64,
        'x' * 128,
        'Café — € — Missoula Pro-Am 2026',
        'Timber! 🌲🪓 🏳️‍🌈',
        '[["heat_id","9"],["t1_run1_22","14.32"],["tournament_id","7"]]',
    ]

    script = f"""
    const fs = require('node:fs');
    const vm = require('node:vm');
    const src = fs.readFileSync({str(js_path)!r}, 'utf8');
    const vectors = {json.dumps(vectors)};
    async function run(withTextEncoder) {{
        const storage = new Map();
        const win = {{ ProAmCurrentUser: {{ issuer_user_id: 1, issuer_role: 'scorer' }} }};
        const ctx = vm.createContext({{
            FormData: class {{}},
            TextEncoder: withTextEncoder ? TextEncoder : undefined,
            URLSearchParams,
            clearTimeout,
            console,
            fetch: async () => {{}},
            Promise,
            setTimeout,
            Uint8Array,
            window: win,
            navigator: {{}},
            localStorage: {{
                get length() {{ return storage.size; }},
                key: (i) => Array.from(storage.keys())[i] || null,
                getItem: (k) => (storage.has(k) ? storage.get(k) : null),
                setItem: (k, v) => storage.set(k, String(v)),
                removeItem: (k) => storage.delete(k),
            }},
        }});
        vm.runInContext(src, ctx);
        const out = [];
        for (const v of vectors) out.push(await win.ProAmOfflineQueue.sha256(v));
        return out;
    }}
    Promise.all([run(true), run(false)]).then(([a, b]) => {{
        console.log(JSON.stringify({{ withTE: a, withoutTE: b }}));
    }});
    """
    proc = subprocess.run([node, '-e', script], capture_output=True, text=True, check=True)
    result = json.loads(proc.stdout.strip())
    expected = [hashlib.sha256(v.encode('utf-8')).hexdigest() for v in vectors]
    assert result['withTE'] == expected
    assert result['withoutTE'] == expected


def test_shadow_marks_generated_context_urns_valid_and_postable(app, db_session):
    tournament, ev_pro, users = _seed_tournament_with_users(db_session)
    client = app.test_client()
    _login_user(client, users[User.ROLE_ADMIN])

    prep = client.post(
        f'/scheduling/{tournament.id}/events/{ev_pro.id}/shadow-marks',
        data={'action': 'prepare', 'prediction_as_of': '2026-07-01'},
        follow_redirects=True,
    )
    assert prep.status_code == 200
    html = prep.get_data(as_text=True)
    assert 'id="shadow-context"' in html

    opts_map: dict[str, list[str]] = {}
    for sid in (
        'unknown-context-subject-id',
        'venue-subject-id',
        'venue-code',
        'material-id',
        'batch-id',
        'weather-subject-id',
        'run-subject-id',
        'entrant-run-id',
    ):
        match = re.search(rf'<select[^>]*id="{sid}"[^>]*>(.*?)</select>', html, re.S)
        assert match is not None, f'Missing select #{sid}'
        vals = [v for v in re.findall(r'value="([^"]*)"', match.group(1)) if v]
        assert vals, f'No values in #{sid}'
        for val in vals:
            assert _NAMESPACED_RE.fullmatch(val), f'Invalid URN {val!r} in #{sid}'
        opts_map[sid] = vals

    def post_ctx(cur_html: str, payload: dict[str, str]) -> str:
        tok_match = re.search(r'name="expected_context_token"\s+value="([^"]+)"', cur_html)
        assert tok_match is not None
        payload['expected_context_token'] = tok_match.group(1)
        res = client.post(
            f'/scheduling/{tournament.id}/events/{ev_pro.id}/shadow-marks',
            data=payload,
            follow_redirects=True,
        )
        assert res.status_code == 200
        out = res.get_data(as_text=True)
        assert 'bg-danger' not in out
        return out

    h = post_ctx(
        html,
        {
            'action': 'record_context_venue',
            'subject_id': opts_map['venue-subject-id'][0],
            'venue_code': opts_map['venue-code'][0],
        },
    )
    h = post_ctx(
        h,
        {
            'action': 'record_context_material',
            'material_id': opts_map['material-id'][0],
            'batch_id': opts_map['batch-id'][0],
            'identity_source': 'scanned',
            'quality_code': 'select',
            'moisture_percent': '12.5',
        },
    )
    h = post_ctx(
        h,
        {
            'action': 'record_context_weather',
            'subject_id': opts_map['weather-subject-id'][0],
            'temperature_f': '72',
            'humidity_percent': '45',
            'wind_mph': '5',
            'precipitation_code': 'none',
        },
    )
    h = post_ctx(
        h,
        {
            'action': 'record_context_run_observation',
            'subject_id': opts_map['run-subject-id'][0],
            'entrant_run_id': opts_map['entrant-run-id'][0],
            'equipment_code': 'axe-1',
            'rest_minutes': '20',
            'observation_code': 'rested',
        },
    )
    post_ctx(
        h,
        {
            'action': 'record_context_unknown',
            'factor': 'material_identity',
            'subject_type': 'material',
            'subject_id': opts_map['material-id'][0],
        },
    )
