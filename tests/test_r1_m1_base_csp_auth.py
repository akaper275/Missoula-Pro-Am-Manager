"""Tests for R1 Milestone M1 (`M1-base-csp-auth`):
- Single #confirmModal confirmation (no double confirm), requestSubmit(), non-danger styling
- Zero inline event handlers in owned templates + csp_handlers.js capture-phase image error handling & history back
- Synchronous onboarding.js load before {% block extra_js %}
- Scorer & registrar sidebar visibility + strict role-based link gating
- Sidebar aggregator split counts (college vs pro), saw_hand flag, and outbox health badge (zero Jinja ORM queries)
- Info toast blue styling, mobile drawer / sidebar ARIA attributes, School Captain entry, and error page request_id + Go Back
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from database import db
from models import Event, Heat, Team, Tournament
from models.user import User
from services.sidebar_aggregator import sidebar_context

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def m1_seed(app, db_session):
    """Seed users across roles and a tournament with college, pro, and saw_hand heats."""
    roles = {
        'm1_admin': 'admin',
        'm1_judge': 'judge',
        'm1_scorer': 'scorer',
        'm1_registrar': 'registrar',
        'm1_viewer': 'viewer',
        'm1_spectator': 'spectator',
        'm1_competitor': 'competitor',
    }
    users = {}
    for uname, role in roles.items():
        u = User.query.filter_by(username=uname).first()
        if not u:
            u = User(username=uname, role=role)
            u.set_password(uname)
            db_session.add(u)
            db_session.flush()
        users[role] = u

    t = Tournament(name='M1 Base Test 2026', year=2026, status='college_active')
    db_session.add(t)
    db_session.flush()

    team = Team(
        tournament_id=t.id,
        team_code='UM-M1',
        school_name='University of Montana',
        school_abbreviation='UM',
        status='active',
    )
    db_session.add(team)
    db_session.flush()

    ev_college = Event(
        tournament_id=t.id,
        name='Underhand Hard Hit',
        event_type='college',
        gender='M',
        scoring_type='hits',
        stand_type='underhand',
    )
    ev_pro = Event(
        tournament_id=t.id,
        name='Single Buck',
        event_type='pro',
        gender='M',
        scoring_type='time',
        stand_type='saw_hand',
    )
    db_session.add_all([ev_college, ev_pro])
    db_session.flush()

    # 2 pending college heats, 1 pending pro heat, 1 completed pro heat
    h_c1 = Heat(event_id=ev_college.id, heat_number=1, run_number=1, status='pending')
    h_c2 = Heat(event_id=ev_college.id, heat_number=2, run_number=1, status='pending')
    h_p1 = Heat(event_id=ev_pro.id, heat_number=1, run_number=1, status='pending')
    h_p2 = Heat(event_id=ev_pro.id, heat_number=2, run_number=1, status='completed')
    db_session.add_all([h_c1, h_c2, h_p1, h_p2])
    db_session.flush()

    return {
        'tournament': t,
        'team': team,
        'users': users,
        'ev_college': ev_college,
        'ev_pro': ev_pro,
    }


def _login_as(client, user: User):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)


# ---------------------------------------------------------------------------
# P0.6: Zero inline event handlers & CSP handler behavior
# ---------------------------------------------------------------------------

class TestCSPInlineHandlersRemoved:
    OWNED_TEMPLATES = [
        'templates/base.html',
        'templates/_sidebar.html',
        'templates/role_entry.html',
        'templates/auth/login.html',
        'templates/errors/403.html',
        'templates/errors/404.html',
        'templates/errors/500.html',
    ]

    @pytest.mark.parametrize('rel_path', OWNED_TEMPLATES)
    def test_no_inline_event_attributes_in_owned_templates(self, rel_path):
        content = (ROOT / rel_path).read_text(encoding='utf-8')
        matches = re.findall(r'\bon(?:click|error|submit|change|load)\s*=', content, flags=re.IGNORECASE)
        assert not matches, f'{rel_path} still contains inline event handler(s): {matches}'

    def test_rendered_role_entry_and_login_use_data_hide_on_error(self, app, m1_seed):
        client = app.test_client()
        for path in ('/', '/auth/login'):
            res = client.get(path)
            assert res.status_code == 200
            html = res.get_data(as_text=True)
            assert 'data-hide-on-error="parent-opacity"' in html
            assert not re.search(r'\bonerror\s*=', html, flags=re.IGNORECASE)
            assert not re.search(r'\bonclick\s*=', html, flags=re.IGNORECASE)

    def test_csp_handlers_js_behavior_in_node(self):
        node = shutil.which('node')
        if not node:
            pytest.skip('node not available')

        js_path = ROOT / 'static' / 'js' / 'csp_handlers.js'
        script = f"""
        const assert = require('assert');
        const fs = require('fs');
        const vm = require('vm');

        function makeHarness(hasModal) {{
            const listeners = {{}};
            const imgs = [
                {{
                    tagName: 'IMG',
                    complete: true,
                    naturalWidth: 0,
                    style: {{}},
                    parentElement: {{ style: {{}} }},
                    attrs: {{ 'data-hide-on-error': 'parent-opacity' }},
                    hasAttribute(k) {{ return k in this.attrs; }},
                    getAttribute(k) {{ return this.attrs[k]; }},
                }},
            ];
            let confirmCalls = 0;
            let backCalls = 0;
            let assignedUrl = null;

            const doc = {{
                readyState: 'complete',
                addEventListener(type, fn, capture) {{
                    listeners[type] = listeners[type] || [];
                    listeners[type].push({{ fn, capture: Boolean(capture) }});
                }},
                getElementById(id) {{
                    return id === 'confirmModal' && hasModal ? {{ id: 'confirmModal' }} : null;
                }},
                querySelectorAll(sel) {{
                    return sel === 'img[data-hide-on-error]' ? imgs : [];
                }},
            }};
            const win = {{
                confirm() {{ confirmCalls += 1; return false; }},
                print() {{}},
                close() {{}},
                history: {{ length: 2, back() {{ backCalls += 1; }} }},
                location: {{ reload() {{}}, assign(u) {{ assignedUrl = u; }} }},
            }};
            const ctx = vm.createContext({{ document: doc, window: win }});
            vm.runInContext(fs.readFileSync({str(js_path)!r}, 'utf8'), ctx);
            return {{ listeners, imgs, getConfirmCalls: () => confirmCalls, getBackCalls: () => backCalls, getAssigned: () => assignedUrl }};
        }}

        // 1. Broken image swept on load + late error event captured
        const h1 = makeHarness(true);
        assert.strictEqual(h1.imgs[0].parentElement.style.opacity, '0');
        const errListener = h1.listeners.error[0];
        assert.strictEqual(errListener.capture, true);
        const lateImg = {{
            tagName: 'IMG',
            style: {{}},
            attrs: {{ 'data-hide-on-error': 'display' }},
            hasAttribute(k) {{ return k in this.attrs; }},
            getAttribute(k) {{ return this.attrs[k]; }},
        }};
        errListener.fn({{ target: lateImg }});
        assert.strictEqual(lateImg.style.display, 'none');

        // 2. When #confirmModal exists, csp_handlers.js does NOT call window.confirm
        let prevented = false;
        h1.listeners.submit[0].fn({{
            target: {{ tagName: 'FORM', hasAttribute: () => true, getAttribute: () => 'Sure?' }},
            preventDefault() {{ prevented = true; }},
            stopPropagation() {{}},
            stopImmediatePropagation() {{}},
        }});
        assert.strictEqual(h1.getConfirmCalls(), 0);
        assert.strictEqual(prevented, false);

        // 3. When #confirmModal is absent, csp_handlers.js falls back to window.confirm once
        const h2 = makeHarness(false);
        let prevented2 = false;
        h2.listeners.submit[0].fn({{
            target: {{ tagName: 'FORM', hasAttribute: () => true, getAttribute: () => 'Sure?' }},
            preventDefault() {{ prevented2 = true; }},
            stopPropagation() {{}},
            stopImmediatePropagation() {{}},
        }});
        assert.strictEqual(h2.getConfirmCalls(), 1);
        assert.strictEqual(prevented2, true);

        // 4. [data-history-back] triggers history.back()
        const backTarget = {{
            closest(sel) {{ return sel === '[data-history-back]' ? this : null; }},
        }};
        h1.listeners.click[0].fn({{ target: backTarget, preventDefault() {{}} }});
        assert.strictEqual(h1.getBackCalls(), 1);
        """
        proc = subprocess.run([node, '-e', script], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f'Node check failed:\n{proc.stderr}\n{proc.stdout}'


# ---------------------------------------------------------------------------
# P0.2 & P0.7 & P2.6: base.html modal, onboarding.js order, toast & ARIA
# ---------------------------------------------------------------------------

class TestBaseShellContracts:
    def test_base_html_confirm_modal_uses_request_submit_and_non_danger_class(self):
        base_src = (ROOT / 'templates' / 'base.html').read_text(encoding='utf-8')
        assert 'form.requestSubmit' in base_src
        assert "confirmBtn.className = 'btn btn-warning btn-sm';" in base_src
        assert "button:not([type])[data-confirm]" in base_src
        assert "input[type=\"submit\"][data-confirm]" in base_src
        assert 'e.stopImmediatePropagation()' in base_src

    def test_onboarding_js_loads_synchronously_before_extra_js(self, app, m1_seed):
        client = app.test_client()
        tid = m1_seed['tournament'].id
        res = client.get(f'/portal/spectator/{tid}')
        assert res.status_code == 200
        html = res.get_data(as_text=True)

        ob_match = re.search(r'<script[^>]*src="[^"]*js/onboarding\.js[^"]*"[^>]*>', html)
        assert ob_match is not None
        assert 'defer' not in ob_match.group(0).lower()

        extra_idx = html.find('ProAmOnboarding.show')
        assert extra_idx != -1, 'Expected spectator dashboard extra_js script to render'
        assert ob_match.start() < extra_idx, 'onboarding.js must execute before {% block extra_js %}'

    def test_info_toast_uses_blue_styling(self, app, m1_seed):
        client = app.test_client()
        with client.session_transaction() as sess:
            sess['_flashes'] = [('info', 'Info notice for operators')]
        res = client.get('/auth/login')
        assert res.status_code == 200
        html = res.get_data(as_text=True)
        assert 'Info notice for operators' in html
        assert 'bg-info' in html
        assert 'rgba(59,142,232,0.95)' in html
        assert 'bi-info-circle-fill' in html

    def test_mobile_drawer_and_sidebar_aria_attributes(self, app, m1_seed):
        client = app.test_client()
        _login_as(client, m1_seed['users']['judge'])
        tid = m1_seed['tournament'].id
        res = client.get(f'/tournament/{tid}')
        assert res.status_code == 200
        html = res.get_data(as_text=True)

        assert 'id="mobileNavToggle"' in html
        assert 'aria-expanded="false"' in html
        assert 'aria-controls="appSidebar"' in html
        assert 'aria-controls="sb-entries"' in html
        assert 'aria-controls="sb-scoring"' in html
        assert 'aria-controls="sb-results"' in html


# ---------------------------------------------------------------------------
# P1.1 & P1.6 & P2.2: Roles, Sidebar Permissions & Sidebar Aggregator
# ---------------------------------------------------------------------------

class TestRoleSidebarAndAggregator:
    def test_can_access_ops_sidebar_property(self):
        assert User(username='a', role='admin').can_access_ops_sidebar is True
        assert User(username='j', role='judge').can_access_ops_sidebar is True
        assert User(username='s', role='scorer').can_access_ops_sidebar is True
        assert User(username='r', role='registrar').can_access_ops_sidebar is True
        assert User(username='c', role='competitor').can_access_ops_sidebar is False
        assert User(username='sp', role='spectator').can_access_ops_sidebar is False
        assert User(username='v', role='viewer').can_access_ops_sidebar is False

    def test_sidebar_template_has_zero_orm_queries(self):
        src = (ROOT / 'templates' / '_sidebar.html').read_text(encoding='utf-8')
        assert '.filter_by(' not in src
        assert '.query.' not in src

    def test_scorer_sees_permitted_sidebar_links_only(self, app, m1_seed):
        client = app.test_client()
        _login_as(client, m1_seed['users']['scorer'])
        tid = m1_seed['tournament'].id
        res = client.get(f'/scheduling/{tid}/events')
        assert res.status_code == 200
        html = res.get_data(as_text=True)

        assert 'id="appSidebar"' in html
        assert 'id="mobileNavToggle"' in html
        sb_match = re.search(r'<nav id="appSidebar"[\s\S]*?</nav>', html)
        assert sb_match is not None
        sidebar_html = sb_match.group(0)

        # Permitted sections/links
        assert 'Build Schedule' in sidebar_html
        assert 'Friday Operations' in sidebar_html
        assert 'Saturday Operations' in sidebar_html
        assert 'All Results' in sidebar_html
        assert 'Pro Payouts' in sidebar_html
        # Forbidden links must not be rendered for scorer in sidebar
        assert 'College Operations' not in sidebar_html
        assert 'Pro Operations' not in sidebar_html
        assert 'Configure Payouts' not in sidebar_html
        assert 'Virtual Woodboss' not in sidebar_html
        assert 'STRATHMARK Sync' not in sidebar_html
        assert f'/tournament/{tid}"' not in sidebar_html
        assert 'Audit Log' not in sidebar_html

    def test_registrar_sees_permitted_sidebar_links_only(self, app, m1_seed):
        client = app.test_client()
        _login_as(client, m1_seed['users']['registrar'])
        tid = m1_seed['tournament'].id
        res = client.get(f'/registration/{tid}/college')
        assert res.status_code == 200
        html = res.get_data(as_text=True)

        assert 'id="appSidebar"' in html
        assert 'id="mobileNavToggle"' in html
        sb_match = re.search(r'<nav id="appSidebar"[\s\S]*?</nav>', html)
        assert sb_match is not None
        sidebar_html = sb_match.group(0)

        # Permitted sections/links
        assert 'College Operations' in sidebar_html
        assert 'Event Fees' in sidebar_html
        assert 'Fee Tracker' in sidebar_html
        assert 'All Results' in sidebar_html
        assert 'College Standings' in sidebar_html
        assert 'Pro Payouts' in sidebar_html
        # Forbidden links must not be rendered for registrar
        assert 'Pro Operations' not in sidebar_html
        assert 'ALA Report' not in sidebar_html
        assert 'Friday Operations' not in sidebar_html
        assert 'Saturday Operations' not in sidebar_html
        assert 'Configure Events' not in sidebar_html
        assert 'Configure Payouts' not in sidebar_html
        assert 'Virtual Woodboss' not in sidebar_html
        assert 'STRATHMARK Sync' not in sidebar_html
        assert 'Audit Log' not in sidebar_html

    @pytest.mark.parametrize('role', ['viewer', 'spectator'])
    def test_viewer_and_spectator_do_not_see_ops_sidebar(self, app, m1_seed, role):
        client = app.test_client()
        _login_as(client, m1_seed['users'][role])
        tid = m1_seed['tournament'].id
        res = client.get(f'/reporting/{tid}/all-results')
        assert res.status_code == 200
        html = res.get_data(as_text=True)
        assert 'id="appSidebar"' not in html
        assert 'id="mobileNavToggle"' not in html

    def test_sidebar_context_splits_college_pro_and_outbox_health(self, app, m1_seed, db_session):
        from datetime import date

        from models import EventResult, ProCompetitor
        from models.shadow_handicap import (
            ShadowHandicapRun,
            ShadowOutcomeRevision,
            ShadowSettlementOutbox,
        )

        tid = m1_seed['tournament'].id
        ev_pro = m1_seed['ev_pro']
        judge = m1_seed['users']['judge']

        p1 = ProCompetitor(tournament_id=tid, name='Pro One', gender='M')
        p2 = ProCompetitor(tournament_id=tid, name='Pro Two', gender='M')
        db_session.add_all([p1, p2])
        db_session.flush()

        er1 = EventResult(
            event_id=ev_pro.id,
            competitor_id=p1.id,
            competitor_type='pro',
            competitor_name=p1.name,
            result_value=42.5,
            status='completed',
        )
        er2 = EventResult(
            event_id=ev_pro.id,
            competitor_id=p2.id,
            competitor_type='pro',
            competitor_name=p2.name,
            result_value=44.0,
            status='completed',
        )
        db_session.add_all([er1, er2])
        db_session.flush()

        run = ShadowHandicapRun(
            run_id='missoula:run:m1-outbox-test',
            request_id='missoula:request:m1-outbox-test',
            consumer_id='missoula:consumer:m1-test',
            tournament_id=tid,
            event_id=ev_pro.id,
            event_occurrence_id='missoula:occurrence:m1-test',
            field_run_id='missoula:field-run:m1-test',
            run_revision='missoula:run-rev:1',
            authority='shadow',
            lifecycle='outcomes-complete',
            lifecycle_version=1,
            context_version=0,
            prediction_as_of=date(2026, 4, 1),
            roster_fingerprint='0' * 64,
            schedule_fingerprint='1' * 64,
            wood_fingerprint='2' * 64,
            active_input_fingerprint='3' * 64,
            observation_schema_version='1.0',
            observation_fingerprint='6' * 64,
            input_snapshot_json='{}',
            input_snapshot_sha256='7' * 64,
            created_by_id=judge.id,
        )
        db_session.add(run)
        db_session.flush()

        rev1 = ShadowOutcomeRevision(
            outcome_revision_id='missoula:outcome:m1-1',
            run_id=run.id,
            event_result_id=er1.id,
            revision=1,
            classification='valid_finish',
            raw_elapsed_seconds=42.5,
            official_value=42.5,
            source='manual',
            actor_id=judge.id,
            reason_code='scored',
        )
        rev2 = ShadowOutcomeRevision(
            outcome_revision_id='missoula:outcome:m1-2',
            run_id=run.id,
            event_result_id=er2.id,
            revision=1,
            classification='valid_finish',
            raw_elapsed_seconds=44.0,
            official_value=44.0,
            source='manual',
            actor_id=judge.id,
            reason_code='scored',
        )
        db_session.add_all([rev1, rev2])
        db_session.flush()

        outbox_failed = ShadowSettlementOutbox(
            outbox_id='missoula:outbox:m1-failed',
            run_id=run.id,
            outcome_revision_id=rev1.outcome_revision_id,
            schema_version='1.0',
            action='settle',
            payload_json='{}',
            payload_sha256='4' * 64,
            actor_id=judge.id,
            delivery_actor_id=judge.id,
            delivery_status='retryable-failed',
            attempt_count=2,
        )
        outbox_pending = ShadowSettlementOutbox(
            outbox_id='missoula:outbox:m1-pending',
            run_id=run.id,
            outcome_revision_id=rev2.outcome_revision_id,
            schema_version='1.0',
            action='settle',
            payload_json='{}',
            payload_sha256='5' * 64,
            actor_id=judge.id,
            delivery_actor_id=judge.id,
            delivery_status='pending',
            attempt_count=0,
        )
        db_session.add_all([outbox_failed, outbox_pending])
        db_session.flush()

        ctx = sidebar_context(tid)
        assert ctx['unscored_college_heats'] == 2
        assert ctx['unscored_pro_heats'] == 1
        assert ctx['has_saw_hand_events'] is True
        assert ctx['shadow_outbox_failed'] == 1
        assert ctx['shadow_outbox_pending'] == 1

        # Unknown / falsy tournament IDs degrade safely
        assert sidebar_context(None)['has_saw_hand_events'] is False
        assert sidebar_context(999999)['shadow_outbox_failed'] == 0

        # Admin sidebar renders split badges, Saw Block Status, and STRATHMARK Sync outbox badge
        client = app.test_client()
        _login_as(client, m1_seed['users']['admin'])
        res = client.get(f'/tournament/{tid}')
        assert res.status_code == 200
        html = res.get_data(as_text=True)
        assert 'Saw Block Status' in html
        assert '/strathmark/status' in html
        assert '1 failed outbox item(s)' in html


# ---------------------------------------------------------------------------
# P1.7 & P2.6: School Captain entry & error pages request_id + Go Back
# ---------------------------------------------------------------------------

class TestRoleEntryAndErrorPages:
    def test_role_entry_includes_school_captain_link(self, app, m1_seed):
        res = app.test_client().get('/')
        assert res.status_code == 200
        html = res.get_data(as_text=True)
        assert '/portal/school-access' in html
        assert 'College School Captain' in html

    def test_404_renders_request_id_and_back_button(self, app, m1_seed):
        res_404 = app.test_client().get('/definitely-missing-m1-page', headers={'X-Request-ID': 'req-m1-404'})
        assert res_404.status_code == 404
        html_404 = res_404.get_data(as_text=True)
        assert 'req-m1-404' in html_404
        assert 'data-history-back' in html_404
        assert 'Go Back' in html_404
        csp_404 = res_404.headers.get('Content-Security-Policy', '')
        nonce_404 = re.search(r"'nonce-([^']+)'", csp_404).group(1)
        assert f'<script nonce="{nonce_404}"' in html_404

    def test_403_renders_request_id_and_back_button(self, app, m1_seed):
        client_403 = app.test_client()
        _login_as(client_403, m1_seed['users']['spectator'])
        tid = m1_seed['tournament'].id
        res_403 = client_403.get(f'/tournament/{tid}', headers={'X-Request-ID': 'req-m1-403'})
        assert res_403.status_code == 403
        html_403 = res_403.get_data(as_text=True)
        assert 'req-m1-403' in html_403
        assert 'data-history-back' in html_403
        assert 'Go Back' in html_403
        csp_403 = res_403.headers.get('Content-Security-Policy', '')
        nonce_403 = re.search(r"'nonce-([^']+)'", csp_403).group(1)
        assert f'<script nonce="{nonce_403}"' in html_403

    def test_500_template_renders_request_id_and_back_button(self, app):
        from flask import g, render_template

        with app.test_request_context('/synthetic-500'):
            g.request_id = 'req-m1-500'
            html_500 = render_template('errors/500.html')

        assert 'req-m1-500' in html_500
        assert 'data-history-back' in html_500
        assert 'Go Back' in html_500
        assert not db.session.dirty
