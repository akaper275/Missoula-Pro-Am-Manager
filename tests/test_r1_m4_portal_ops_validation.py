"""Regression tests for Requirement R1 Milestone M4 (portal, ops, validation, gear parse, CSP)."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from jinja2 import nodes

import services.background_jobs  # noqa: F401 — ensure BackgroundJob is in metadata under TEST_USE_CREATE_ALL
from tests.conftest import (
    make_college_competitor,
    make_event,
    make_heat,
    make_pro_competitor,
    make_team,
    make_tournament,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _login_admin(app, client, username: str = 'm4_admin'):
    from database import db
    from models.user import User

    user = User.query.filter_by(username=username).first()
    if not user:
        user = User(username=username, role='admin', display_name='Head Judge Alex')
        user.set_password('m4_pass')
        db.session.add(user)
        db.session.flush()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
    return user


def _extract_csrf_token(html: str, action_fragment: str) -> str:
    form_match = re.search(
        r'<form\b[^>]*action="[^"]*' + re.escape(action_fragment) + r'[^"]*"[^>]*>(.*?)</form>',
        html,
        re.DOTALL | re.IGNORECASE,
    )
    assert form_match, f'Expected form matching action {action_fragment!r}'
    token_match = re.search(
        r'name="csrf_token"\s+value="([^"]+)"|value="([^"]+)"\s+name="csrf_token"',
        form_match.group(1),
    )
    assert token_match, f'Expected csrf_token hidden input inside form {action_fragment!r}'
    return token_match.group(1) or token_match.group(2)


class TestM4TemplateContractsAndCSP:
    """Verify P0.2, P0.6, P0.7 static and rendered template invariants for M4 files."""

    M4_TEMPLATES = [
        'templates/tournament_detail.html',
        'templates/tournament_setup.html',
        'templates/portal/spectator_dashboard.html',
        'templates/portal/kiosk.html',
        'templates/ops_dashboard.html',
        'templates/college/team_detail.html',
        'templates/reporting/ala_membership_report.html',
        'templates/pro/gear_parse_review.html',
        'templates/validation/dashboard.html',
        'templates/validation/college.html',
        'templates/validation/pro.html',
    ]

    @pytest.mark.parametrize('rel_path', M4_TEMPLATES)
    def test_no_inline_event_handlers_in_m4_templates(self, rel_path):
        src = (REPO_ROOT / rel_path).read_text(encoding='utf-8')
        assert not re.search(r'\bon(click|error|change|submit|load)\s*=', src, re.IGNORECASE), (
            f'Inline event handler found in {rel_path}'
        )

    @pytest.mark.parametrize('rel_path', [
        'templates/tournament_detail.html',
        'templates/tournament_setup.html',
        'templates/portal/spectator_dashboard.html',
    ])
    def test_extra_js_block_is_not_nested_inside_content(self, app, rel_path):
        src = (REPO_ROOT / rel_path).read_text(encoding='utf-8')
        ast = app.jinja_env.parse(src)

        top_blocks = [n for n in ast.body if isinstance(n, nodes.Block)]
        block_names = [b.name for b in top_blocks]
        assert 'content' in block_names
        assert 'extra_js' in block_names

        content_block = next(b for b in top_blocks if b.name == 'content')
        nested_blocks = list(content_block.find_all(nodes.Block))
        nested_names = [b.name for b in nested_blocks if b is not content_block]
        assert 'extra_js' not in nested_names, (
            f'{rel_path} still nests {{% block extra_js %}} inside {{% block content %}}'
        )

    @pytest.mark.parametrize('rel_path', [
        'templates/tournament_setup.html',
        'templates/college/team_detail.html',
    ])
    def test_no_duplicate_native_confirm_listener(self, rel_path):
        src = (REPO_ROOT / rel_path).read_text(encoding='utf-8')
        assert "querySelectorAll('form[data-confirm]')" not in src
        assert 'querySelectorAll("form[data-confirm]")' not in src

    def test_spectator_dashboard_renders_onboarding_once(self, app, db_session):
        t = make_tournament(db_session, name='M4 Spec Dash', status='college_active')
        db_session.flush()
        client = app.test_client()
        resp = client.get(f'/portal/spectator/{t.id}')
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert html.count("ProAmOnboarding.show('spectator'") == 1

    def test_team_detail_and_ala_report_use_data_confirm(self, app, db_session):
        t = make_tournament(db_session, name='M4 Team ALA')
        team = make_team(db_session, t, code='UM-B', school='Univ Montana', abbrev='UM')
        comp = make_college_competitor(db_session, t, team, 'Pat Tester', 'M')
        team.status = 'invalid'
        team.set_validation_errors([{
            'type': 'missing_partner',
            'message': 'Missing partner',
            'competitor_id': comp.id,
            'competitor_name': comp.name,
            'event_name': 'Double Buck',
        }])
        p_ala = make_pro_competitor(db_session, t, 'Pro One', 'M')
        p_ala.is_ala_member = False
        db_session.flush()

        client = app.test_client()
        _login_admin(app, client)

        r_team = client.get(f'/registration/{t.id}/college/team/{team.id}')
        assert r_team.status_code == 200
        team_html = r_team.get_data(as_text=True)
        assert 'data-confirm="Override validation and mark this team as valid despite errors?"' in team_html
        assert 'data-confirm-danger' in team_html
        assert 'onclick=' not in team_html

        team.is_override = True
        db_session.flush()
        r_team_ovr = client.get(f'/registration/{t.id}/college/team/{team.id}')
        assert 'data-confirm="Remove the override and re-run validation?' in r_team_ovr.get_data(as_text=True)

        # Avoid unused variable warning while ensuring member row rendered
        assert comp.name in team_html

        r_ala = client.get(f'/reporting/ala-membership-report/{t.id}')
        assert r_ala.status_code == 200
        ala_html = r_ala.get_data(as_text=True)
        assert 'data-confirm="Send ALA report to americanlumberjacks@gmail.com?"' in ala_html
        assert 'onclick=' not in ala_html


class TestM4DayTransitionCSRF:
    """P0.1: Start College Day and Advance to Pro Day forms carry CSRF tokens and work with CSRF on."""

    def test_day_transition_forms_contain_and_enforce_csrf(self, monkeypatch):
        from database import db
        from models import Event, Heat, Team, Tournament
        from models.competitor import CollegeCompetitor, ProCompetitor
        from models.user import User
        from tests.db_test_utils import create_test_app, drop_test_db

        prev_bg_app = services.background_jobs._app
        monkeypatch.delenv('WTF_CSRF_ENABLED', raising=False)
        csrf_app, db_handle = create_test_app()
        csrf_app.config['WTF_CSRF_ENABLED'] = True
        csrf_app.config['WTF_CSRF_CHECK_DEFAULT'] = True
        csrf_app.config['TESTING'] = True
        try:
            with csrf_app.app_context():
                user = User(username='m4_csrf_admin', role='admin', display_name='CSRF Judge')
                user.set_password('m4_pass')
                db.session.add(user)

                t = Tournament(name='M4 CSRF Day', year=2026, status='setup')
                db.session.add(t)
                db.session.flush()

                team = Team(
                    tournament_id=t.id,
                    team_code='UM-CSRF',
                    school_name='UM',
                    school_abbreviation='UM',
                )
                db.session.add(team)
                db.session.flush()

                c1 = CollegeCompetitor(
                    tournament_id=t.id, team_id=team.id, name='C One', gender='M', status='active',
                )
                p1 = ProCompetitor(
                    tournament_id=t.id, name='P One', gender='M', status='active',
                )
                db.session.add(c1)
                db.session.add(p1)
                ev = Event(
                    tournament_id=t.id, name='Underhand', event_type='college',
                    scoring_type='time', stand_type='underhand',
                )
                db.session.add(ev)
                db.session.flush()
                h = Heat(event_id=ev.id, heat_number=1, run_number=1, status='pending')
                db.session.add(h)
                db.session.flush()
                h.set_roster('college', [c1.id])
                db.session.commit()
                tid = t.id
                uid = user.id

            with csrf_app.test_client() as client:
                with client.session_transaction() as sess:
                    sess['_user_id'] = str(uid)

                # Setup -> Start College Day
                r_setup = client.get(f'/tournament/{tid}')
                assert r_setup.status_code == 200
                html_setup = r_setup.get_data(as_text=True)
                assert html_setup.count("fetch('/tournament/") == 1
                csrf_college = _extract_csrf_token(html_setup, '/activate/college')

                # Missing CSRF token rejected -> CSRFError handler redirects & flashes, status unchanged
                r_bad = client.post(
                    f'/tournament/{tid}/activate/college',
                    headers={'Referer': f'http://localhost/tournament/{tid}'},
                    follow_redirects=False,
                )
                assert r_bad.status_code == 302
                with csrf_app.app_context():
                    assert db.session.get(Tournament, tid).status == 'setup'

                # Valid CSRF token succeeds
                r_ok_college = client.post(
                    f'/tournament/{tid}/activate/college',
                    data={'csrf_token': csrf_college},
                    follow_redirects=False,
                )
                assert r_ok_college.status_code == 302
                with csrf_app.app_context():
                    assert db.session.get(Tournament, tid).status == 'college_active'

                # College Active -> Advance to Pro Day
                r_col = client.get(f'/tournament/{tid}')
                assert r_col.status_code == 200
                csrf_pro = _extract_csrf_token(r_col.get_data(as_text=True), '/activate/pro')

                r_bad_pro = client.post(
                    f'/tournament/{tid}/activate/pro',
                    headers={'Referer': f'http://localhost/tournament/{tid}'},
                    follow_redirects=False,
                )
                assert r_bad_pro.status_code == 302
                with csrf_app.app_context():
                    assert db.session.get(Tournament, tid).status == 'college_active'

                r_ok_pro = client.post(
                    f'/tournament/{tid}/activate/pro',
                    data={'csrf_token': csrf_pro},
                    follow_redirects=False,
                )
                assert r_ok_pro.status_code == 302
                with csrf_app.app_context():
                    assert db.session.get(Tournament, tid).status == 'pro_active'
        finally:
            services.background_jobs._app = prev_bg_app
            with csrf_app.app_context():
                db.session.remove()
                db.engine.dispose()
            drop_test_db(db_handle)


class TestM4KioskAndOpsDashboard:
    """P1.5 (kiosk icons + auto-refresh) and P1.6 (ops dashboard resolved names + data-reload)."""

    def test_kiosk_includes_bootstrap_icons_and_auto_refresh(self, app, db_session):
        t = make_tournament(db_session, name='M4 Kiosk', status='pro_active')
        db_session.flush()
        client = app.test_client()
        resp = client.get(f'/portal/kiosk/{t.id}')
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert 'vendor/bootstrap-icons/font/bootstrap-icons.min.css' in html
        assert 'REFRESH_INTERVAL_MS = 60000' in html
        assert 'refreshKioskData' in html
        assert 'Auto-refresh 60s' in html

    def test_ops_dashboard_resolves_competitor_and_judge_names(self, app, db_session):
        from database import db
        from models.audit_log import AuditLog

        t = make_tournament(db_session, name='M4 Ops Names', status='pro_active')
        team = make_team(db_session, t, code='UM-Z')
        c_comp = make_college_competitor(db_session, t, team, 'Maya Timber', 'F')
        p_comp = make_pro_competitor(db_session, t, 'Logan Sawyer', 'M')
        db_session.flush()

        client = app.test_client()
        judge = _login_admin(app, client, username='m4_ops_judge')

        # 1. Pro scratch audit entry without competitor_name in details_json
        db.session.add(AuditLog(
            actor_user_id=judge.id,
            action='competitor_scratched',
            entity_type='pro_competitor',
            entity_id=p_comp.id,
            details_json=json.dumps({
                'tournament_id': t.id,
                'scratch_snapshot': {'competitor_type': 'pro'},
            }),
        ))
        # 2. College scratch audit entry without actor_user_id
        db.session.add(AuditLog(
            actor_user_id=None,
            action='competitor_scratched',
            entity_type='college_competitor',
            entity_id=c_comp.id,
            details_json=json.dumps({
                'tournament_id': t.id,
                'scratch_snapshot': {'competitor_type': 'college'},
            }),
        ))
        from models.user import User

        username_only_judge = User(username='fallback_judge', role='judge', display_name=None)
        username_only_judge.set_password('judge_pass')
        db.session.add(username_only_judge)
        db_session.flush()

        # 3. Missing competitor ID fallback + username fallback when display_name is None
        db.session.add(AuditLog(
            actor_user_id=username_only_judge.id,
            action='competitor_scratched',
            entity_type='pro_competitor',
            entity_id=888888,
            details_json=json.dumps({'tournament_id': t.id}),
        ))
        db_session.flush()

        resp = client.get(f'/tournament/{t.id}/ops-dashboard')
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        assert 'data-reload' in html
        assert 'onclick=' not in html
        assert 'Logan Sawyer' in html
        assert 'Maya Timber (UM-Z)' in html or 'Maya Timber' in html
        assert 'Head Judge Alex' in html
        assert 'System' in html
        assert f'Judge #{judge.id}' not in html
        assert 'Competitor #888888' in html
        assert 'fallback_judge' in html


class TestM4TournamentSetupAndValidation:
    """P1.7: Setup tab order/default and validation remediation links."""

    def test_tournament_setup_tab_order_and_default(self, app, db_session):
        t = make_tournament(db_session, name='M4 Setup Tabs')
        db_session.flush()
        client = app.test_client()
        _login_admin(app, client)

        resp = client.get(f'/tournament/{t.id}/setup')
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        pos_settings = html.index('id="tab-btn-settings"')
        pos_events = html.index('id="tab-btn-events"')
        pos_wood = html.index('id="tab-btn-wood"')
        pos_payouts = html.index('id="tab-btn-payouts"')
        assert pos_settings < pos_events < pos_wood < pos_payouts

        # Default active tab is settings
        assert 'id="tab-btn-settings"' in html
        assert 'class="tab-pane fade show active" id="tab-settings"' in html
        assert "params.get('tab') || 'settings'" in html

        # Explicit ?tab=payouts still works
        r_pay = client.get(f'/tournament/{t.id}/setup?tab=payouts')
        assert r_pay.status_code == 200
        assert 'class="tab-pane fade show active" id="tab-payouts"' in r_pay.get_data(as_text=True)

    def test_validation_pages_render_remediation_links(self, app, db_session):
        t = make_tournament(db_session, name='M4 Validation Links')
        team = make_team(db_session, t, code='UM-VAL')
        # Small team (1 male, 0 female) -> TEAM_TOO_SMALL, INSUFFICIENT_MALES, INSUFFICIENT_FEMALES
        c1 = make_college_competitor(db_session, t, team, 'Solo Student', 'M', events=[])
        # Pro with unpaid fees, non-ALA, no events -> warnings
        p1 = make_pro_competitor(db_session, t, 'Pro Unpaid', 'M', events=[])
        p1.is_ala_member = False
        p1.entry_fees = json.dumps({'1': 50.0})
        p1.fees_paid = json.dumps({'1': False})
        # Pro gear-sharing conflict heat -> GEAR_SHARING_CONFLICT
        p2 = make_pro_competitor(
            db_session, t, 'Pro Gear A', 'M',
            events=['Underhand'], gear_sharing={'Underhand': 'Pro Gear B'},
        )
        p3 = make_pro_competitor(
            db_session, t, 'Pro Gear B', 'M',
            events=['Underhand'], gear_sharing={'Underhand': 'Pro Gear A'},
        )
        ev = make_event(
            db_session, t, 'Underhand', event_type='pro',
            stand_type='underhand', max_stands=1,
        )
        make_heat(db_session, ev, competitors=[p2.id, p3.id])
        assert c1.id is not None
        db_session.flush()

        client = app.test_client()
        _login_admin(app, client)

        r_dash = client.get(f'/tournament/{t.id}/validation/')
        assert r_dash.status_code == 200
        dash_html = r_dash.get_data(as_text=True)
        assert 'Fix / Action' in dash_html
        assert f'/registration/{t.id}/college/team/{team.id}' in dash_html
        assert f'/registration/{t.id}/college' in dash_html
        assert f'/registration/{t.id}/pro/{p1.id}' in dash_html
        assert f'/reporting/{t.id}/pro/fee-tracker' in dash_html
        assert f'/registration/{t.id}/pro/gear-sharing' in dash_html
        assert f'/scheduling/{t.id}/events' in dash_html

        r_col = client.get(f'/tournament/{t.id}/validation/college')
        assert r_col.status_code == 200
        col_html = r_col.get_data(as_text=True)
        assert f'/registration/{t.id}/college/team/{team.id}' in col_html
        assert f'/registration/{t.id}/college' in col_html

        r_pro = client.get(f'/tournament/{t.id}/validation/pro')
        assert r_pro.status_code == 200
        pro_html = r_pro.get_data(as_text=True)
        assert f'/registration/{t.id}/pro/{p1.id}' in pro_html
        assert f'/reporting/{t.id}/pro/fee-tracker' in pro_html
        assert f'/registration/{t.id}/pro/gear-sharing' in pro_html
        assert f'/scheduling/{t.id}/events' in pro_html


class TestM4GearParseReview:
    """P2.4: Empty-state null guard, safe substring highlight, and inline edit on confirm."""

    def test_gear_parse_review_empty_state_has_null_guards(self, app, db_session):
        t = make_tournament(db_session, name='M4 Gear Empty')
        db_session.flush()
        client = app.test_client()
        _login_admin(app, client)

        resp = client.get(f'/registration/{t.id}/pro/gear-sharing/parse-review')
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert 'No competitors have unstructured free-text gear details to parse.' in html
        assert 'if (selectAllBtn)' in html
        assert 'if (clearAllBtn)' in html

    def test_gear_parse_review_highlights_safely_and_persists_inline_edits(self, app, db_session):
        t = make_tournament(db_session, name='M4 Gear Review')
        ev = make_event(db_session, t, 'Single Buck', event_type='pro', stand_type='saw_hand')
        p1 = make_pro_competitor(
            db_session, t, 'Alice Cutter', 'F',
            events=['Single Buck'],
        )
        p2 = make_pro_competitor(
            db_session, t, 'Bob Sawyer', 'M',
            events=['Single Buck'],
        )
        p3 = make_pro_competitor(
            db_session, t, 'Carl Woods', 'M',
            events=['Single Buck'],
        )
        p1.gear_sharing_details = 'Sharing Single Buck saw with Bob Sawyer <script>alert(1)</script>'
        db_session.flush()

        client = app.test_client()
        _login_admin(app, client)

        resp = client.get(f'/registration/{t.id}/pro/gear-sharing/parse-review')
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)

        # Matched substrings highlighted, XSS payload escaped
        assert '<mark class="px-1 rounded">' in html
        assert '<script>alert(1)</script>' not in html
        assert '&lt;script&gt;alert(1)&lt;/script&gt;' in html

        # Inline edit input present with datalist
        assert f'name="gear_partner_{p1.id}_{ev.id}"' in html
        assert 'datalist id="proCompetitorNames"' in html
        assert p3.display_name in html

        # Submit inline edit overriding Bob Sawyer -> Carl Woods across parsed keys
        post_resp = client.post(
            f'/registration/{t.id}/pro/gear-sharing/parse-confirm',
            data={
                f'confirm_{p1.id}': 'on',
                f'gear_partner_{p1.id}_{ev.id}': 'Carl Woods',
                f'gear_partner_{p1.id}_category:crosscut': 'Carl Woods',
            },
            follow_redirects=False,
        )
        assert post_resp.status_code == 302
        db_session.refresh(p1)
        db_session.refresh(p3)
        assert p1.get_gear_sharing().get(str(ev.id)) == 'Carl Woods'
        assert p1.get_gear_sharing().get('category:crosscut') == 'Carl Woods'
        assert p3.get_gear_sharing().get(str(ev.id)) == 'Alice Cutter'
        assert p2.get_gear_sharing() == {}

    def test_gear_parse_confirm_blank_inline_edit_skips_entry_and_missing_override_keeps_default(
        self, app, db_session
    ):
        t = make_tournament(db_session, name='M4 Gear Blank & Default')
        ev = make_event(db_session, t, 'Single Buck', event_type='pro', stand_type='saw_hand')
        p1 = make_pro_competitor(db_session, t, 'Alice Two', 'F', events=['Single Buck'])
        p2 = make_pro_competitor(db_session, t, 'Bob Two', 'M', events=['Single Buck'])
        p3 = make_pro_competitor(db_session, t, 'Dan Two', 'M', events=['Single Buck'])
        p1.gear_sharing_details = 'Sharing Single Buck with Bob Two'
        p3.gear_sharing_details = 'Sharing Single Buck with Bob Two'
        db_session.flush()

        client = app.test_client()
        _login_admin(app, client)

        # p1 clears inline input -> skipped; p3 omits inline override -> uses default parsed Bob Two
        post_resp = client.post(
            f'/registration/{t.id}/pro/gear-sharing/parse-confirm',
            data={
                f'confirm_{p1.id}': 'on',
                f'gear_partner_{p1.id}_{ev.id}': '   ',
                f'gear_partner_{p1.id}_category:crosscut': '',
                f'confirm_{p3.id}': 'on',
            },
            follow_redirects=False,
        )
        assert post_resp.status_code == 302
        db_session.refresh(p1)
        db_session.refresh(p3)
        assert p1.get_gear_sharing() == {}
        assert p3.get_gear_sharing().get(str(ev.id)) == 'Bob Two'
        assert p2.get_gear_sharing().get(str(ev.id)) == 'Dan Two'
