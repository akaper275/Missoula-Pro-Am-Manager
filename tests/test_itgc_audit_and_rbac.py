"""Regression tests for M4 ITGC audit immutability, ProxyFix/IP validation, and RBAC user management."""

from __future__ import annotations

import os
import tempfile
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from database import db
from models import AuditLog, Tournament, User
from services import audit as audit_service
from tests.db_test_utils import create_test_app, drop_test_db


def _login_as(app, user_id: int):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user_id)
        sess['_fresh'] = True
    return client


@pytest.fixture(scope='module')
def isolated_app():
    app, handle = create_test_app(use_migrations=True)
    with app.app_context():
        t1 = Tournament(name='ITGC Tournament One', year=2026, status='setup')
        t2 = Tournament(name='ITGC Tournament Two', year=2027, status='setup')
        admin = User(username='itgc_admin', role=User.ROLE_ADMIN)
        admin.set_password('admin-long-pass-123')
        db.session.add_all([t1, t2, admin])
        db.session.commit()
        app.config.update(T1_ID=t1.id, T2_ID=t2.id, ADMIN_ID=admin.id)
    yield app
    with app.app_context():
        db.session.remove()
        db.engine.dispose()
    drop_test_db(handle)


# ---------------------------------------------------------------------------
# (a) manage_users() preserves tournament_id for non-admin staff/spectator
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    'role',
    [
        User.ROLE_JUDGE,
        User.ROLE_SCORER,
        User.ROLE_REGISTRAR,
        User.ROLE_SPECTATOR,
        User.ROLE_VIEWER,
    ],
)
def test_manage_users_preserves_tournament_id_for_non_admin_roles(isolated_app, role):
    app = isolated_app
    client = _login_as(app, app.config['ADMIN_ID'])
    t1_id = app.config['T1_ID']
    t2_id = app.config['T2_ID']
    username = f'scoped_{role}_{uuid.uuid4().hex[:6]}'

    response = client.post(
        '/auth/users',
        data={
            'username': username,
            'password': 'staff-password-123',
            'role': role,
            'tournament_id': str(t1_id),
            'competitor_type': 'pro',
            'competitor_id': '999',
        },
        follow_redirects=False,
    )

    assert response.status_code == 302
    with app.app_context():
        created = User.query.filter_by(username=username).one()
        assert created.tournament_id == t1_id
        assert created.competitor_type is None
        assert created.competitor_id is None
        assert created.can_access_tournament(t1_id) is True
        assert created.can_access_tournament(t2_id) is False


def test_manage_users_forces_tournament_id_none_for_admin(isolated_app):
    app = isolated_app
    client = _login_as(app, app.config['ADMIN_ID'])
    t1_id = app.config['T1_ID']

    response = client.post(
        '/auth/users',
        data={
            'username': 'second_admin_user',
            'password': 'admin-password-123',
            'role': User.ROLE_ADMIN,
            'tournament_id': str(t1_id),
            'competitor_type': 'college',
            'competitor_id': '42',
        },
        follow_redirects=False,
    )

    assert response.status_code == 302
    with app.app_context():
        created = User.query.filter_by(username='second_admin_user').one()
        assert created.tournament_id is None
        assert created.competitor_type is None
        assert created.competitor_id is None


@pytest.mark.parametrize('role', [User.ROLE_JUDGE, User.ROLE_SCORER, User.ROLE_REGISTRAR])
def test_manage_users_rejects_unknown_tournament_id(isolated_app, role):
    app = isolated_app
    client = _login_as(app, app.config['ADMIN_ID'])
    username = f'bad_tid_{role}'

    response = client.post(
        '/auth/users',
        data={
            'username': username,
            'password': 'staff-password-123',
            'role': role,
            'tournament_id': '999999',
        },
        follow_redirects=False,
    )

    assert response.status_code == 302
    with app.app_context():
        assert User.query.filter_by(username=username).first() is None


def test_manage_users_rejects_non_integer_tournament_id_for_judge(isolated_app):
    app = isolated_app
    client = _login_as(app, app.config['ADMIN_ID'])
    username = 'bad_non_int_judge'

    response = client.post(
        '/auth/users',
        data={
            'username': username,
            'password': 'staff-password-123',
            'role': User.ROLE_JUDGE,
            'tournament_id': 'not-an-int',
        },
        follow_redirects=False,
    )

    assert response.status_code == 302
    with app.app_context():
        assert User.query.filter_by(username=username).first() is None


def test_manage_users_allows_unscoped_staff_and_enforces_scoped_rbac(isolated_app):
    app = isolated_app
    admin_client = _login_as(app, app.config['ADMIN_ID'])
    t1_id = app.config['T1_ID']
    t2_id = app.config['T2_ID']

    admin_client.post(
        '/auth/users',
        data={
            'username': 'global_judge',
            'password': 'judge-password-123',
            'role': User.ROLE_JUDGE,
            'tournament_id': '',
        },
        follow_redirects=False,
    )
    admin_client.post(
        '/auth/users',
        data={
            'username': 't1_scorer',
            'password': 'scorer-password-123',
            'role': User.ROLE_SCORER,
            'tournament_id': str(t1_id),
        },
        follow_redirects=False,
    )

    with app.app_context():
        global_judge = User.query.filter_by(username='global_judge').one()
        t1_scorer = User.query.filter_by(username='t1_scorer').one()
        assert global_judge.tournament_id is None
        assert t1_scorer.tournament_id == t1_id
        scorer_id = t1_scorer.id

    scorer_client = _login_as(app, scorer_id)
    assert scorer_client.get(f'/scheduling/{t1_id}/events').status_code != 403
    assert scorer_client.get(f'/scheduling/{t2_id}/events').status_code == 403


# ---------------------------------------------------------------------------
# (b) & (c) ProxyFix + >64-char X-Forwarded-For safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('xff_header', 'expected_ip'),
    [
        ('203.0.113.42', '203.0.113.42'),
        ('198.51.100.1, 203.0.113.42', '203.0.113.42'),
        ('203.0.113.42:54321', '203.0.113.42'),
        ('[2001:db8::1]:8443', '2001:db8::1'),
        ('2001:db8::dead:beef', '2001:db8::dead:beef'),
        ('not-an-ip-address', None),
        ('203.0.113.77, spoofed-garbage-token', None),
        ('x' * 120, None),
        (', '.join(f'192.0.2.{i}' for i in range(1, 25)), '192.0.2.24'),
    ],
)
def test_proxyfix_and_audit_ip_normalization(isolated_app, xff_header, expected_ip):
    app = isolated_app
    client = _login_as(app, app.config['ADMIN_ID'])

    response = client.post(
        '/auth/logout',
        headers={'X-Forwarded-For': xff_header},
        follow_redirects=False,
    )

    assert response.status_code == 302
    with app.app_context():
        entry = AuditLog.query.filter_by(action='logout').order_by(AuditLog.id.desc()).first()
        assert entry is not None
        assert entry.ip_address == expected_ip
        if entry.ip_address is not None:
            assert len(entry.ip_address) <= 64


def test_long_xff_header_does_not_500_precommit_auth_routes(isolated_app):
    app = isolated_app
    client = app.test_client()
    long_chain = ', '.join(f'198.51.100.{i}' for i in range(1, 30))
    assert len(long_chain) > 200

    res_chain = client.post(
        '/auth/login',
        data={'username': 'itgc_admin', 'password': 'admin-long-pass-123'},
        headers={'X-Forwarded-For': long_chain},
        follow_redirects=False,
    )
    assert res_chain.status_code == 302

    res_garbage = client.post(
        '/auth/logout',
        headers={'X-Forwarded-For': 'bad-ip-' + ('z' * 128)},
        follow_redirects=False,
    )
    assert res_garbage.status_code == 302

    with app.app_context():
        login_row = AuditLog.query.filter_by(action='login').order_by(AuditLog.id.desc()).first()
        logout_row = AuditLog.query.filter_by(action='logout').order_by(AuditLog.id.desc()).first()
        assert login_row is not None
        assert login_row.ip_address == '198.51.100.29'
        assert logout_row is not None
        assert logout_row.ip_address is None


def test_long_xff_header_does_not_drop_postcommit_independent_audit_logs(isolated_app, monkeypatch):
    app = isolated_app
    long_xff = ('x' * 120) + ', 203.0.113.55'

    # Exercise the independent-write branch (the PostgreSQL post-commit path)
    # against a clean connection with no outer write transaction active.
    monkeypatch.setattr(audit_service, '_supports_independent_write', lambda: True)

    with app.app_context():
        with app.test_request_context('/reporting/test', method='POST', headers={'X-Forwarded-For': long_xff}):
            audit_service.log_action('postcommit_probe', 'tournament', entity_id=app.config['T1_ID'])

        entry = AuditLog.query.filter_by(action='postcommit_probe').one()
        assert entry.ip_address == '203.0.113.55'
        assert len(entry.ip_address) <= 64


def test_spoofed_leftmost_xff_not_trusted_when_proxyfix_hop_is_invalid(isolated_app):
    app = isolated_app
    client = _login_as(app, app.config['ADMIN_ID'])

    response = client.post(
        '/auth/logout',
        headers={'X-Forwarded-For': '203.0.113.77, spoofed-garbage-token'},
        follow_redirects=False,
    )

    assert response.status_code == 302
    with app.app_context():
        entry = AuditLog.query.filter_by(action='logout').order_by(AuditLog.id.desc()).first()
        assert entry is not None
        assert entry.ip_address is None


def test_audit_ip_truncates_oversized_scope_id_to_64_chars(isolated_app):
    app = isolated_app
    oversized_scoped_v6 = 'fe80::1%' + ('a' * 90)
    with app.app_context():
        with app.test_request_context('/test', headers={'X-Forwarded-For': oversized_scoped_v6}):
            resolved = audit_service._resolve_client_ip()
            if resolved is not None:
                assert len(resolved) <= 64


def test_proxyfix_resolves_forwarded_proto_and_host():
    app, handle = create_test_app()
    captured: dict[str, str | None] = {}

    @app.route('/__proxy_probe')
    def _proxy_probe():
        from flask import request
        captured['remote_addr'] = request.remote_addr
        captured['scheme'] = request.scheme
        captured['host'] = request.host
        captured['script_root'] = request.script_root
        return 'ok', 200

    try:
        res = app.test_client().get(
            '/__proxy_probe',
            headers={
                'X-Forwarded-For': '198.51.100.77',
                'X-Forwarded-Proto': 'https',
                'X-Forwarded-Host': 'proam.example.org',
                'X-Forwarded-Prefix': '/proam',
            },
        )
        assert res.status_code == 200
        assert captured == {
            'remote_addr': '198.51.100.77',
            'scheme': 'https',
            'host': 'proam.example.org',
            'script_root': '/proam',
        }
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        drop_test_db(handle)


# ---------------------------------------------------------------------------
# (d) audit_logs immutability triggers & ORM listeners (migrated + create_all)
# ---------------------------------------------------------------------------


def _assert_audit_logs_immutable(app):
    with app.app_context():
        entry = AuditLog(action='immutable_probe', entity_type='user', entity_id=1)
        db.session.add(entry)
        db.session.commit()
        entry_id = entry.id

        # 1. ORM UPDATE must be rejected
        entry.action = 'tampered'
        with pytest.raises(ValueError, match='append-only'):
            db.session.flush()
        db.session.rollback()

        # 2. ORM DELETE must be rejected
        persisted = db.session.get(AuditLog, entry_id)
        assert persisted is not None
        db.session.delete(persisted)
        with pytest.raises(ValueError, match='append-only'):
            db.session.flush()
        db.session.rollback()

        # 3. Direct SQL UPDATE must be rejected by DB trigger
        with pytest.raises(DBAPIError, match='append-only'):
            db.session.execute(
                text("UPDATE audit_logs SET action = 'tampered' WHERE id = :id"),
                {'id': entry_id},
            )
        db.session.rollback()

        # 4. Direct SQL DELETE must be rejected by DB trigger
        with pytest.raises(DBAPIError, match='append-only'):
            db.session.execute(
                text('DELETE FROM audit_logs WHERE id = :id'),
                {'id': entry_id},
            )
        db.session.rollback()

        # Original row remains intact
        intact = db.session.get(AuditLog, entry_id)
        assert intact is not None
        assert intact.action == 'immutable_probe'


def test_audit_logs_immutability_under_migrations(isolated_app):
    _assert_audit_logs_immutable(isolated_app)


def test_audit_logs_immutability_under_create_all():
    tmp = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
    db_path = tmp.name
    tmp.close()
    old_db_url = os.environ.get('DATABASE_URL')
    os.environ['DATABASE_URL'] = f'sqlite:///{db_path}'
    try:
        from app import create_app

        app = create_app()
        app.config.update(
            TESTING=True,
            SQLALCHEMY_DATABASE_URI=f'sqlite:///{db_path}',
            WTF_CSRF_ENABLED=False,
            RATELIMIT_ENABLED=False,
        )
        with app.app_context():
            db.engine.dispose()
            db.create_all()
        _assert_audit_logs_immutable(app)
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        finalizer = app.extensions.get('sqlite_process_fence_finalizer')
        if finalizer is not None and finalizer.alive:
            finalizer()
    finally:
        if old_db_url is None:
            os.environ.pop('DATABASE_URL', None)
        else:
            os.environ['DATABASE_URL'] = old_db_url
        try:
            os.unlink(db_path)
        except OSError:
            pass
