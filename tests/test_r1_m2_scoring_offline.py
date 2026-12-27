"""Regression tests for Requirement R1 Milestone M2 (scoring & offline queue)."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from database import db
from models import AuditLog, EventResult, ScoreSubmissionReceipt, Tournament, User
from services.scoring_workflow import canonical_score_payload_sha256
from tests.conftest import (
    make_event,
    make_event_result,
    make_heat,
    make_pro_competitor,
    make_tournament,
)
from tests.db_test_utils import create_test_app

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope='module', autouse=True)
def _ensure_receipt_table(app):
    with app.app_context():
        ScoreSubmissionReceipt.__table__.create(bind=db.engine, checkfirst=True)
    yield


def _login_user(client, db_session, *, role: str = User.ROLE_ADMIN) -> User:
    user = User(username=f'm2-{role}-{uuid4().hex[:8]}', role=role)
    user.set_password('test-password-123')
    db_session.add(user)
    db_session.flush()
    with client.session_transaction() as session_data:
        session_data['_user_id'] = str(user.id)
    return user


def _run_node(script: str) -> str:
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required for JS DOM behavioral tests')
    proc = subprocess.run(
        [node, '-e', script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f'Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}'
    return proc.stdout


def test_payout_templates_remove_duplicate_form_confirm_listeners(client, db_session):
    _login_user(client, db_session, role=User.ROLE_ADMIN)
    tournament = make_tournament(db_session, name=f'Payout M2 {uuid4().hex[:6]}')
    event = make_event(
        db_session,
        tournament,
        'Underhand',
        event_type='pro',
        scoring_type='time',
        stand_type='underhand',
    )
    db_session.flush()

    r_cfg = client.get(f'/scoring/{tournament.id}/event/{event.id}/payouts')
    r_mgr = client.get(f'/scoring/{tournament.id}/pro/payout-manager')
    assert r_cfg.status_code == 200
    assert r_mgr.status_code == 200
    assert "document.querySelectorAll('form[data-confirm]')" not in r_cfg.get_data(as_text=True)
    assert "document.querySelectorAll('form[data-confirm]')" not in r_mgr.get_data(as_text=True)


def test_enter_heat_renders_handicap_columns_numpad_metadata_and_dark_tokens(client, db_session):
    _login_user(client, db_session, role=User.ROLE_ADMIN)
    tournament = make_tournament(db_session, name=f'Handicap UI {uuid4().hex[:6]}')
    event = make_event(
        db_session,
        tournament,
        'Underhand',
        event_type='pro',
        scoring_type='time',
        stand_type='underhand',
        is_handicap=True,
    )
    c1 = make_pro_competitor(db_session, tournament, 'Alice Scratch')
    c2 = make_pro_competitor(db_session, tournament, 'Bob Marked')
    r1 = make_event_result(db_session, event, c1)
    r1.handicap_factor = 0.0
    r2 = make_event_result(db_session, event, c2)
    r2.t1_run1 = 14.0
    r2.t2_run1 = 14.4
    r2.handicap_factor = 18.0
    r2.mark_assigned_at = datetime.now(timezone.utc).replace(tzinfo=None)
    heat = make_heat(
        db_session,
        event,
        competitors=[c1.id, c2.id],
        stand_assignments={str(c1.id): 1, str(c2.id): 2},
    )
    db_session.flush()

    resp = client.get(f'/scoring/{tournament.id}/heat/{heat.id}/enter')
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    # Handicap start mark & estimated completion columns
    assert '<th>Start Mark</th>' in html
    assert '<th>Est. Completion</th>' in html
    assert 'Scratch (0.00s)' in html
    assert '+18.00s' in html
    assert 'data-start-mark="18.00"' in html
    assert f'id="comp_est_{c2.id}"' in html
    assert '32.20s' in html  # (14.0 + 14.4) / 2 + 18.0

    # Numpad metadata & T1/T2 discrepancy modal/badges
    assert 'data-comp-name="Alice Scratch"' in html
    assert 'data-stand="1"' in html
    assert 'data-field-label="T1"' in html
    assert 'data-field-label="T2"' in html
    assert f'id="diff_{c1.id}"' in html
    assert 'id="discrepancyModal"' in html
    assert 'id="insecureContextBanner"' in html

    # Dark-mode tokens & removed P0 defects
    assert 'var(--sx-surface)' in html
    assert 'var(--sx-border)' in html
    assert 'var(--sx-surface-3)' in html
    assert 'var(--sx-text-2)' in html
    assert 'var(--sx-success)' in html
    assert '<thead class="table-proam">' in html
    assert 'background: #fff' not in html
    assert 'dx < -80' not in html
    assert '30500' not in html


def test_pure_js_sha256_matches_python_canonical_payload_digest():
    payload = {
        'request_id': '11111111-2222-4333-8444-555555555555',
        'issuer_user_id': '11',
        'issuer_role': 'scorer',
        'schedule_fingerprint': 'fp-abc',
        'application_build': 'build-1',
        'queued_at': '2026-12-27T00:00:00.000Z',
        't1_run1_42': '14.32',
        't2_run1_42': '14.36',
        'status_42': 'completed',
        'reason_42': 'Timber 🌲',
        'csrf_token': 'ignored-transport',
        'replay_token': 'ignored-transport',
    }
    expected_sha = canonical_score_payload_sha256(payload, tournament_id=7, heat_id=9)

    node_script = f'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('static/js/offline_queue_shared.js', 'utf8');
const storageMap = new Map();
storageMap.set('proam_active_queue_owner_v1', '11:scorer');
const localStorage = {{
    get length() {{ return storageMap.size; }},
    key(i) {{ return Array.from(storageMap.keys())[i] || null; }},
    getItem(k) {{ return storageMap.has(k) ? storageMap.get(k) : null; }},
    setItem(k, v) {{ storageMap.set(k, String(v)); }},
    removeItem(k) {{ storageMap.delete(k); }}
}};
const windowObj = {{
    ProAmCurrentUser: {{issuer_user_id: 11, issuer_role: 'scorer'}},
    crypto: {{ getRandomValues(b) {{ for (let i = 0; i < b.length; i++) b[i] = i + 1; return b; }} }}
}};
const ctx = vm.createContext({{
    FormData: class FormData {{}},
    TextEncoder,
    URLSearchParams,
    clearTimeout,
    console,
    fetch: async () => {{ throw new Error('no fetch'); }},
    localStorage,
    navigator: {{}},
    Promise,
    setTimeout,
    Uint8Array,
    window: windowObj
}});
vm.runInContext(source, ctx, {{filename: 'offline_queue_shared.js'}});

(async () => {{
    const prepared = await windowObj.ProAmOfflineQueue.prepareEntry({{
        request_id: {json.dumps(payload['request_id'])},
        heat_id: 9,
        tournament_id: 7,
        payload: {json.dumps(payload)}
    }}, {{
        tournament_id: 7,
        issuer_user_id: 11,
        issuer_role: 'scorer',
        schedule_fingerprint: 'fp-abc',
        application_build: 'build-1'
    }});
    assert.equal(prepared.payload_sha256, {json.dumps(expected_sha)});
}})().catch(err => {{ console.error(err); process.exit(1); }});
'''
    _run_node(node_script)


def test_enter_heat_js_behavior_immediate_nav_dirty_guard_and_failure_honesty(
    client, db_session
):
    _login_user(client, db_session, role=User.ROLE_ADMIN)
    tournament = make_tournament(db_session, name=f'Enter JS {uuid4().hex[:6]}')
    event = make_event(
        db_session,
        tournament,
        'Underhand',
        event_type='pro',
        scoring_type='time',
        stand_type='underhand',
        is_handicap=True,
    )
    c1 = make_pro_competitor(db_session, tournament, 'Comp One')
    r1 = make_event_result(db_session, event, c1)
    r1.handicap_factor = 5.0
    heat = make_heat(
        db_session,
        event,
        competitors=[c1.id],
        stand_assignments={str(c1.id): 3},
    )
    next_heat = make_heat(
        db_session,
        event,
        heat_number=2,
        competitors=[c1.id],
        stand_assignments={str(c1.id): 4},
    )
    db_session.flush()

    resp = client.get(f'/scoring/{tournament.id}/heat/{heat.id}/enter')
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    # Extract only the inline script inside enter_heat (after offline_queue_shared.js)
    marker = 'window.ProAmOfflineContext ='
    enter_script = html[html.index(marker):]
    enter_script = enter_script[:enter_script.index('</script>')]

    node_script = f'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function makeClassList(initial = []) {{
    const set = new Set(initial);
    return {{
        add(...cls) {{ cls.forEach(c => set.add(c)); }},
        remove(...cls) {{ cls.forEach(c => set.delete(c)); }},
        toggle(c, force) {{
            if (force === undefined) {{
                if (set.has(c)) {{ set.delete(c); return false; }}
                set.add(c); return true;
            }}
            if (force) set.add(c); else set.delete(c);
            return force;
        }},
        contains(c) {{ return set.has(c); }},
        toString() {{ return Array.from(set).join(' '); }}
    }};
}}

function makeEl(tag, opts = {{}}) {{
    const listeners = {{}};
    const el = {{
        tagName: tag.toUpperCase(),
        id: opts.id || '',
        name: opts.name || '',
        type: opts.type || '',
        value: opts.value || '',
        placeholder: opts.placeholder || '',
        checked: Boolean(opts.checked),
        disabled: false,
        dataset: Object.assign({{}}, opts.dataset || {{}}),
        style: Object.assign({{}}, opts.style || {{}}),
        classList: makeClassList(opts.classes || []),
        textContent: opts.textContent || '',
        _innerHTML: '',
        children: [],
        parentNode: null,
        get innerHTML() {{ return this._innerHTML; }},
        set innerHTML(v) {{ this._innerHTML = String(v); }},
        addEventListener(type, fn) {{
            if (!listeners[type]) listeners[type] = [];
            listeners[type].push(fn);
        }},
        dispatchEvent(evt) {{
            evt.target = evt.target || el;
            (listeners[evt.type] || []).forEach(fn => fn(evt));
            if (evt.bubbles && el.parentNode) el.parentNode.dispatchEvent(evt);
        }},
        appendChild(child) {{ child.parentNode = el; el.children.push(child); return child; }},
        remove() {{ if (el.parentNode) el.parentNode.children = el.parentNode.children.filter(c => c !== el); }},
        focus() {{}},
        blur() {{}},
        closest(sel) {{
            let cur = el;
            while (cur) {{
                if (sel === '.comp-row' && cur.classList.contains('comp-row')) return cur;
                cur = cur.parentNode;
            }}
            return null;
        }},
        querySelector(sel) {{ return el.querySelectorAll(sel)[0] || null; }},
        querySelectorAll(sel) {{
            const out = [];
            function walk(node) {{
                for (const c of node.children || []) {{
                    let match = false;
                    if (sel === 'input,select' && (c.tagName === 'INPUT' || c.tagName === 'SELECT')) match = true;
                    else if (sel === 'input[type="number"]' && c.tagName === 'INPUT' && c.type === 'number') match = true;
                    else if (sel === 'select.status-select' && c.tagName === 'SELECT' && c.classList.contains('status-select')) match = true;
                    else if (sel === 'select[name^="status_"]' && c.tagName === 'SELECT' && c.name.startsWith('status_')) match = true;
                    else if (sel === '.comp-row' && c.classList.contains('comp-row')) match = true;
                    else if (sel === '.dual-timer-avg' && c.classList.contains('dual-timer-avg')) match = true;
                    else if (sel === '.np-btn[data-val]' && c.classList.contains('np-btn') && c.dataset.val !== undefined) match = true;
                    else if (sel === '.quick-dnf' && c.classList.contains('quick-dnf')) match = true;
                    else if (sel === '.quick-scratch' && c.classList.contains('quick-scratch')) match = true;
                    else if (sel.startsWith('[name="') && c.name === sel.slice(7, -2)) match = true;
                    else if (sel.startsWith('input.dual-timer-t1[data-comp="') && c.classList.contains('dual-timer-t1') && c.dataset.comp === sel.slice(31, -2)) match = true;
                    else if (sel.startsWith('input.dual-timer-t2[data-comp="') && c.classList.contains('dual-timer-t2') && c.dataset.comp === sel.slice(31, -2)) match = true;
                    else if (sel.startsWith('input.reason-input[data-comp="') && c.classList.contains('reason-input') && c.dataset.comp === sel.slice(30, -2)) match = true;
                    else if (sel === '[data-bs-dismiss="toast"]' && c.dataset.bsDismiss === 'toast') match = true;
                    if (match) out.push(c);
                    walk(c);
                }}
            }}
            walk(el);
            return out;
        }}
    }};
    return el;
}}

const body = makeEl('body');
const form = makeEl('form', {{id: 'heatEntryForm', dataset: {{heatForm: ''}}}});
const csrf = makeEl('input', {{name: 'csrf_token', type: 'hidden', value: 'tok-123'}});
const reqId = makeEl('input', {{name: 'request_id', type: 'hidden', value: 'req-init'}});
const qAt = makeEl('input', {{name: 'queued_at', type: 'hidden', value: ''}});
const pSha = makeEl('input', {{name: 'payload_sha256', type: 'hidden', value: ''}});
const rTok = makeEl('input', {{name: 'replay_token', type: 'hidden', value: ''}});

const row = makeEl('tr', {{
    classes: ['comp-row'],
    dataset: {{compId: '{c1.id}', compName: 'Comp One', stand: '3', startMark: '5.00'}}
}});
const t1 = makeEl('input', {{
    name: 't1_run1_{c1.id}', type: 'number',
    classes: ['result-input', 'dual-timer-t1'],
    dataset: {{comp: '{c1.id}', fieldLabel: 'T1'}}
}});
const t2 = makeEl('input', {{
    name: 't2_run1_{c1.id}', type: 'number',
    classes: ['result-input', 'dual-timer-t2'],
    dataset: {{comp: '{c1.id}', fieldLabel: 'T2'}}
}});
const avgBadge = makeEl('span', {{id: 'avg_{c1.id}', classes: ['dual-timer-avg'], dataset: {{unit: 's'}}, textContent: '—'}});
const diffBadge = makeEl('span', {{id: 'diff_{c1.id}', classes: ['dual-timer-diff', 'd-none']}});
const estBadge = makeEl('span', {{id: 'comp_est_{c1.id}', textContent: '—'}});
const statusSel = makeEl('select', {{name: 'status_{c1.id}', classes: ['status-select'], dataset: {{comp: '{c1.id}'}}, value: 'completed'}});
const reasonInp = makeEl('input', {{name: 'reason_{c1.id}', classes: ['reason-input'], dataset: {{comp: '{c1.id}'}}, style: {{display: 'none'}}}});

[t1, t2, avgBadge, diffBadge, estBadge, statusSel, reasonInp].forEach(c => row.appendChild(c));
[csrf, reqId, qAt, pSha, rTok, row].forEach(c => form.appendChild(c));

const saveBtn = makeEl('button', {{id: 'savePrimaryBtn'}});
const saveNextBtn = makeEl('button', {{id: 'saveNextBtn', dataset: {{nextUrl: '/scoring/{tournament.id}/heat/{next_heat.id}/enter'}}}});
const syncBtn = makeEl('button', {{id: 'syncPendingBtn'}});
const statusBox = makeEl('div', {{id: 'offlineStatusBox', classes: ['alert', 'd-none']}});
const insecureBanner = makeEl('div', {{id: 'insecureContextBanner', classes: ['alert', 'd-none']}});
const netLabel = makeEl('small', {{id: 'netStatusLabel'}});
const tabletBtn = makeEl('button', {{id: 'tabletModeBtn'}});
const autoAdvTgl = makeEl('input', {{id: 'autoAdvanceToggle', type: 'checkbox'}});
const numpadToggle = makeEl('button', {{id: 'numpadToggleBtn'}});
const markAllBtn = makeEl('button', {{id: 'markAllCompleteBtn'}});
const overlay = makeEl('div', {{id: 'numpadOverlay'}});
const npDisplay = makeEl('div', {{id: 'numpadDisplay'}});
const npLabel = makeEl('div', {{id: 'numpadLabel'}});
const npCancel = makeEl('button', {{id: 'npCancel'}});
const npBack = makeEl('button', {{id: 'npBackspace'}});
const npConfirm = makeEl('button', {{id: 'npConfirm'}});
const tieEl = makeEl('span', {{id: 'tie_{c1.id}'}});
const discrepancyModal = makeEl('div', {{id: 'discrepancyModal'}});
const discrepancyList = makeEl('ul', {{id: 'discrepancyList'}});
const discrepancyConfirmBtn = makeEl('button', {{id: 'discrepancyConfirmBtn'}});

const byId = {{
    heatEntryForm: form,
    savePrimaryBtn: saveBtn,
    saveNextBtn: saveNextBtn,
    syncPendingBtn: syncBtn,
    offlineStatusBox: statusBox,
    insecureContextBanner: insecureBanner,
    netStatusLabel: netLabel,
    tabletModeBtn: tabletBtn,
    autoAdvanceToggle: autoAdvTgl,
    numpadToggleBtn: numpadToggle,
    markAllCompleteBtn: markAllBtn,
    numpadOverlay: overlay,
    numpadDisplay: npDisplay,
    numpadLabel: npLabel,
    npCancel: npCancel,
    npBackspace: npBack,
    npConfirm: npConfirm,
    discrepancyModal: discrepancyModal,
    discrepancyList: discrepancyList,
    discrepancyConfirmBtn: discrepancyConfirmBtn,
    'avg_{c1.id}': avgBadge,
    'diff_{c1.id}': diffBadge,
    'comp_est_{c1.id}': estBadge,
    'tie_{c1.id}': tieEl
}};
[form, saveBtn, saveNextBtn, syncBtn, statusBox, insecureBanner, netLabel, tabletBtn,
 autoAdvTgl, numpadToggle, markAllBtn, overlay, npDisplay, npLabel, npCancel, npBack,
 npConfirm, discrepancyModal, discrepancyList, discrepancyConfirmBtn, tieEl].forEach(e => body.appendChild(e));

const docListeners = {{}};
const winListeners = {{}};
const documentObj = {{
    body,
    activeElement: null,
    createElement(tag) {{ return makeEl(tag); }},
    getElementById(id) {{ return byId[id] || null; }},
    querySelector(sel) {{ return body.querySelector(sel); }},
    querySelectorAll(sel) {{ return body.querySelectorAll(sel); }},
    addEventListener(type, fn) {{
        if (!docListeners[type]) docListeners[type] = [];
        docListeners[type].push(fn);
    }}
}};

let navigatedTo = null;
let beacons = [];
const windowObj = {{
    isSecureContext: false,
    confirm: () => modalConfirmed,
    alert: () => {{}},
    location: {{
        search: '',
        pathname: '/scoring/{tournament.id}/heat/{heat.id}/enter',
        get href() {{ return navigatedTo || ''; }},
        set href(v) {{ navigatedTo = v; }}
    }},
    addEventListener(type, fn) {{
        if (!winListeners[type]) winListeners[type] = [];
        winListeners[type].push(fn);
    }}
}};

let modalConfirmed = true;
let queuedItems = [{{
    heat_id: {heat.id},
    url: '/scoring/{tournament.id}/heat/{heat.id}/enter',
    payload: {{
        t1_run1_{c1.id}: '12.00',
        t2_run1_{c1.id}: '12.20',
        status_{c1.id}: 'dnf',
        reason_{c1.id}: 'Dropped axe'
    }}
}}];
let failUpsert = false;

windowObj.ProAmOfflineQueue = {{
    key: 'proam_heat_score_queue_v1',
    read() {{ return queuedItems; }},
    async prepareEntry(entry) {{
        entry.request_id = '11111111-1111-4111-8111-111111111111';
        entry.payload_sha256 = 'a'.repeat(64);
        return entry;
    }},
    async upsert(entry) {{
        if (failUpsert) throw new Error('localStorage quota / crypto error');
        queuedItems = [entry];
    }},
    async syncEntry(entry) {{
        return {{
            entry,
            data: {{
                ok: true,
                undo_heat_id: {heat.id},
                redirect_url: '/scoring/{tournament.id}/event/{event.id}/results',
                receipt: {{accepted: true}}
            }}
        }};
    }},
    async removeVerified() {{ queuedItems = []; }}
}};

const lsMap = new Map();
const localStorage = {{
    getItem(k) {{ return lsMap.has(k) ? lsMap.get(k) : null; }},
    setItem(k, v) {{ lsMap.set(k, String(v)); }},
    removeItem(k) {{ lsMap.delete(k); }}
}};

const ctx = vm.createContext({{
    document: documentObj,
    window: windowObj,
    navigator: {{
        onLine: true,
        sendBeacon(url, data) {{ beacons.push({{url, data}}); return true; }}
    }},
    localStorage,
    URLSearchParams,
    FormData: class FormData {{ append() {{}} }},
    Event: class Event {{ constructor(type, opts = {{}}) {{ this.type = type; this.bubbles = Boolean(opts.bubbles); }} }},
    history: {{ replaceState() {{}} }},
    fetch: async () => ({{ ok: false, json: async () => ({{}}) }}),
    confirm: () => modalConfirmed,
    alert: () => {{}},
    setTimeout: () => 0,
    console,
    Promise
}});

vm.runInContext({json.dumps(enter_script)}, ctx, {{filename: 'enter_heat.inline.js'}});
(docListeners.DOMContentLoaded || []).forEach(fn => fn());

(async () => {{
    // 1. Non-HTTPS warning banner shown when window.isSecureContext === false
    assert.equal(insecureBanner.classList.contains('d-none'), false);

    // 2. prefillFromQueue restored dual-timer average, handicap completion, and reason visibility
    assert.equal(avgBadge.textContent, '12.10s');
    assert.equal(estBadge.textContent, '17.10s');
    assert.equal(reasonInp.style.display, '');

    // 3. beforeunload does NOT fire when not dirty; does NOT release lock
    const cleanUnload = {{ defaultPrevented: false, returnValue: undefined, preventDefault() {{ this.defaultPrevented = true; }} }};
    (winListeners.beforeunload || []).forEach(fn => fn(cleanUnload));
    assert.equal(cleanUnload.defaultPrevented, false);
    assert.equal(beacons.length, 0);

    // 4. Editing marks form dirty and updates discrepancy badge when |T1-T2| > 0.50
    statusSel.value = 'completed';
    t1.value = '10.00';
    t2.value = '11.20';
    t1.dispatchEvent({{type: 'input', bubbles: true}});
    assert.equal(diffBadge.classList.contains('d-none'), false);
    assert.equal(diffBadge.textContent, 'Δ 1.20');
    assert.equal(estBadge.textContent, '15.60s'); // avg 10.60 + mark 5.00

    const dirtyUnload = {{ defaultPrevented: false, returnValue: undefined, preventDefault() {{ this.defaultPrevented = true; }} }};
    (winListeners.beforeunload || []).forEach(fn => fn(dirtyUnload));
    assert.equal(dirtyUnload.defaultPrevented, true);
    assert.equal(beacons.length, 0);

    // 5. Numpad displays Stand — Name — Field
    numpadToggle.dispatchEvent({{type: 'click'}});
    t1.dispatchEvent({{type: 'focus'}});
    assert.equal(npLabel.textContent, 'Stand 3 — Comp One — T1');
    npCancel.dispatchEvent({{type: 'click'}});

    // 6. Discrepancy prompt cancel resets nextHeatOverride and aborts submit
    modalConfirmed = false;
    saveNextBtn.dispatchEvent({{type: 'click'}});
    form.dispatchEvent({{type: 'submit', preventDefault() {{}}}});
    await new Promise(r => setImmediate(r));
    assert.equal(navigatedTo, null);

    // 7. Failing before local persistence shows failure alert-danger, NOT "Saved locally"
    modalConfirmed = true;
    failUpsert = true;
    form.dispatchEvent({{type: 'submit', preventDefault() {{}}}});
    await new Promise(r => setImmediate(r));
    assert.equal(statusBox.classList.contains('alert-danger'), true);
    assert.ok(statusBox.innerHTML.includes('NOT saved locally'));
    assert.equal(navigatedTo, null);

    // 8. Clicking Save Results (after cancelling Save & Next) saves and redirects to event results (not nextHeat)
    failUpsert = false;
    saveBtn.dispatchEvent({{type: 'click'}});
    form.dispatchEvent({{type: 'submit', preventDefault() {{}}}});
    await new Promise(r => setImmediate(r));
    assert.equal(navigatedTo, '/scoring/{tournament.id}/event/{event.id}/results?undo_heat={heat.id}');

    // 9. pagehide releases lock
    (winListeners.pagehide || []).forEach(fn => fn());
    assert.equal(beacons.length, 1);
    assert.ok(beacons[0].url.endsWith('/scoring/{tournament.id}/heat/{heat.id}/release-lock'));
}})().catch(err => {{ console.error(err); process.exit(1); }});
'''
    _run_node(node_script)


def test_enter_heat_undo_toast_runs_even_when_next_heat_is_locked(client, db_session):
    _login_user(client, db_session, role=User.ROLE_ADMIN)
    other = _login_user(client, db_session, role=User.ROLE_JUDGE)
    tournament = make_tournament(db_session, name=f'Locked Next {uuid4().hex[:6]}')
    event = make_event(
        db_session,
        tournament,
        'Underhand',
        event_type='pro',
        scoring_type='time',
        stand_type='underhand',
    )
    c1 = make_pro_competitor(db_session, tournament, 'Locked Comp')
    heat = make_heat(db_session, event, competitors=[c1.id], stand_assignments={str(c1.id): 1})
    heat.locked_by_user_id = other.id
    heat.locked_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db_session.flush()

    resp = client.get(f'/scoring/{tournament.id}/heat/{heat.id}/enter?undo_heat=99')
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert html.index('initUndoToastFromQuery') < html.index('if (lockBlocked) return')


def test_offline_ops_and_event_results_handle_dual_timer_and_handicap(client, db_session):
    _login_user(client, db_session, role=User.ROLE_ADMIN)
    tournament = make_tournament(db_session, name=f'Dual Offline {uuid4().hex[:6]}')
    event = make_event(
        db_session,
        tournament,
        'Underhand',
        event_type='pro',
        scoring_type='time',
        stand_type='underhand',
        is_handicap=True,
    )
    c1 = make_pro_competitor(db_session, tournament, 'Front Marker')
    c2 = make_pro_competitor(db_session, tournament, 'Back Marker')
    r1 = make_event_result(db_session, event, c1)
    r1.handicap_factor = 3.0
    r2 = make_event_result(db_session, event, c2)
    r2.handicap_factor = 20.0
    db_session.flush()

    ops_resp = client.get(f'/scoring/{tournament.id}/offline-ops')
    res_resp = client.get(f'/scoring/{tournament.id}/event/{event.id}/results')
    assert ops_resp.status_code == 200
    assert res_resp.status_code == 200

    ops_html = ops_resp.get_data(as_text=True)
    res_html = res_resp.get_data(as_text=True)
    assert 'entrie(s)' not in ops_html
    assert 'window.ProAmOfflineQueue.key' in res_html
    assert "meta[name=\"csrf-token\"]" in res_html

    ops_script = ops_html[ops_html.index('window.ProAmOfflineContext ='):]
    ops_script = ops_script[:ops_script.index('</script>')]

    res_script = res_html[res_html.index('// SECURITY FIX (CSO #1):'):]
    res_script = res_script[:res_script.index('</script>')]

    node_script = f'''
const assert = require('node:assert/strict');
const vm = require('node:vm');

function makeNode(id = '') {{
    return {{
        id,
        textContent: '',
        innerHTML: '',
        className: '',
        disabled: false,
        style: {{}},
        dataset: {{}},
        classList: {{
            _s: new Set(),
            add(...c) {{ c.forEach(x => this._s.add(x)); }},
            remove(...c) {{ c.forEach(x => this._s.delete(x)); }},
            toggle(c, f) {{ if (f) this._s.add(c); else this._s.delete(c); }},
            contains(c) {{ return this._s.has(c); }}
        }},
        addEventListener() {{}},
        querySelectorAll() {{ return []; }},
        querySelector() {{ return null; }},
        appendChild() {{}},
        remove() {{}}
    }};
}}

// 1. Verify offline_ops counts dual-timer entries properly
const opsEls = {{
    queueBody: makeNode('queueBody'),
    queueCount: makeNode('queueCount'),
    opsStatus: makeNode('opsStatus'),
    networkStatus: makeNode('networkStatus'),
    syncAllBtn: makeNode('syncAllBtn'),
    prepareOfflineBtn: makeNode('prepareOfflineBtn'),
    preparedStatus: makeNode('preparedStatus'),
    preparedDetail: makeNode('preparedDetail'),
    prepareProgress: makeNode('prepareProgress'),
    legacyQueueCount: makeNode('legacyQueueCount'),
    exportBtn: makeNode('exportBtn'),
    importFile: makeNode('importFile'),
    clearBtn: makeNode('clearBtn'),
    drainLegacyBtn: makeNode('drainLegacyBtn')
}};
const opsDocListeners = {{}};
const opsWindow = {{
    addEventListener() {{}},
    ProAmOfflineQueue: {{
        key: 'proam_heat_score_queue_v1',
        read() {{
            return [{{
                request_id: 'req-dual',
                tournament_id: {tournament.id},
                event_id: {event.id},
                heat_id: 12,
                requires_dual_runs: true,
                run_number: 2,
                queued_at: '2026-12-27T00:00:00Z',
                payload: {{
                    t1_run2_{c1.id}: '14.00',
                    t2_run2_{c1.id}: '14.20',
                    status_{c2.id}: 'dnf'
                }}
            }}];
        }},
        ageState() {{ return 'ready'; }},
        bindingState() {{ return 'ready'; }}
    }}
}};
const opsCtx = vm.createContext({{
    document: {{
        getElementById(id) {{ return opsEls[id] || makeNode(id); }},
        addEventListener(t, fn) {{ opsDocListeners[t] = fn; }}
    }},
    window: opsWindow,
    navigator: {{ onLine: true }},
    console
}});
vm.runInContext({json.dumps(ops_script)}, opsCtx);
opsDocListeners.DOMContentLoaded();
assert.equal(opsEls.queueCount.textContent, '1');
assert.ok(opsEls.queueBody.innerHTML.includes('Heat 12 (Run 2)'));
assert.ok(opsEls.queueBody.innerHTML.includes('<td>2</td>'), opsEls.queueBody.innerHTML);

// 2. Verify event_results ranks dual-timer queued heat with handicap start marks
const resEls = {{
    liveStandingsPanel: makeNode('liveStandingsPanel'),
    liveStandingsBody: makeNode('liveStandingsBody'),
    liveHeatProgress: makeNode('liveHeatProgress'),
    offlinePlacingsCard: makeNode('offlinePlacingsCard'),
    offlinePlacingsBody: makeNode('offlinePlacingsBody'),
    offlinePendingCount: makeNode('offlinePendingCount')
}};
const resDocListeners = {{}};
const resWindow = {{
    location: {{ search: '', pathname: '/' }},
    addEventListener() {{}},
    ProAmOfflineQueue: {{
        key: 'proam_heat_score_queue_v1',
        read() {{
            return [{{
                request_id: 'req-hc',
                tournament_id: {tournament.id},
                event_id: {event.id},
                heat_id: 12,
                run_number: 1,
                competitor_names: {{ '{c1.id}': 'Front Marker', '{c2.id}': 'Back Marker' }},
                payload: {{
                    t1_run1_{c1.id}: '59.90',
                    t2_run1_{c1.id}: '60.10',
                    status_{c1.id}: 'completed',
                    t1_run1_{c2.id}: '39.90',
                    t2_run1_{c2.id}: '40.10',
                    status_{c2.id}: 'completed'
                }}
            }}];
        }}
    }}
}};
const metaEl = {{ getAttribute(name) {{ return name === 'content' ? 'meta-csrf-val' : null; }} }};
const resCtx = vm.createContext({{
    document: {{
        body: makeNode('body'),
        getElementById(id) {{ return resEls[id] || makeNode(id); }},
        querySelector(sel) {{ return sel === 'meta[name="csrf-token"]' ? metaEl : null; }},
        querySelectorAll() {{ return []; }},
        addEventListener(t, fn) {{ resDocListeners[t] = fn; }}
    }},
    window: resWindow,
    URLSearchParams,
    IntersectionObserver: class IntersectionObserver {{ observe() {{}} }},
    fetch: async () => ({{ json: async () => ({{ rows: [], heats_completed: 0, heats_total: 0 }}) }}),
    setInterval: () => 0,
    setTimeout: () => 0,
    history: {{ replaceState() {{}} }},
    console
}});
vm.runInContext({json.dumps(res_script)}, resCtx);
resDocListeners.DOMContentLoaded();
assert.equal(resEls.offlinePlacingsCard.classList.contains('d-none'), false);
// Back Marker: 40.00 + 20.00 = 60.00s beats Front Marker: 60.00 + 3.00 = 63.00s
const htmlOut = resEls.offlinePlacingsBody.innerHTML;
assert.ok(htmlOut.indexOf('Back Marker') < htmlOut.indexOf('Front Marker'), htmlOut);
assert.ok(htmlOut.includes('60.00s'), htmlOut);
assert.ok(htmlOut.includes('63.00s'), htmlOut);
'''
    _run_node(node_script)


@pytest.mark.parametrize('action_kind', ['quick_dnf', 'quick_scratch', 'mark_all'])
def test_enter_heat_quick_buttons_bubble_change_and_trigger_beforeunload(
    client, db_session, action_kind
):
    _login_user(client, db_session, role=User.ROLE_ADMIN)
    tournament = make_tournament(db_session, name=f'Quick Bubble {uuid4().hex[:6]}')
    event = make_event(
        db_session,
        tournament,
        'Underhand',
        event_type='pro',
        scoring_type='time',
        stand_type='underhand',
    )
    c1 = make_pro_competitor(db_session, tournament, 'Quick Comp')
    heat = make_heat(
        db_session,
        event,
        competitors=[c1.id],
        stand_assignments={str(c1.id): 1},
    )
    db_session.flush()

    resp = client.get(f'/scoring/{tournament.id}/heat/{heat.id}/enter')
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    marker = 'window.ProAmOfflineContext ='
    enter_script = html[html.index(marker):]
    enter_script = enter_script[:enter_script.index('</script>')]

    node_script = f'''
const assert = require('node:assert/strict');
const vm = require('node:vm');

function makeClassList(initial = []) {{
    const set = new Set(initial);
    return {{
        add(...cls) {{ cls.forEach(c => set.add(c)); }},
        remove(...cls) {{ cls.forEach(c => set.delete(c)); }},
        toggle(c, force) {{
            if (force === undefined) {{
                if (set.has(c)) {{ set.delete(c); return false; }}
                set.add(c); return true;
            }}
            if (force) set.add(c); else set.delete(c);
            return force;
        }},
        contains(c) {{ return set.has(c); }}
    }};
}}

function makeEl(tag, opts = {{}}) {{
    const listeners = {{}};
    const el = {{
        tagName: tag.toUpperCase(),
        id: opts.id || '',
        name: opts.name || '',
        type: opts.type || '',
        value: opts.value || '',
        placeholder: '',
        checked: false,
        disabled: false,
        dataset: Object.assign({{}}, opts.dataset || {{}}),
        style: Object.assign({{}}, opts.style || {{}}),
        classList: makeClassList(opts.classes || []),
        textContent: '',
        innerHTML: '',
        children: [],
        parentNode: null,
        addEventListener(type, fn) {{
            if (!listeners[type]) listeners[type] = [];
            listeners[type].push(fn);
        }},
        dispatchEvent(evt) {{
            evt.target = evt.target || el;
            (listeners[evt.type] || []).forEach(fn => fn(evt));
            if (evt.bubbles && el.parentNode) el.parentNode.dispatchEvent(evt);
        }},
        appendChild(child) {{ child.parentNode = el; el.children.push(child); return child; }},
        focus() {{}},
        blur() {{}},
        closest() {{ return null; }},
        querySelector(sel) {{ return el.querySelectorAll(sel)[0] || null; }},
        querySelectorAll(sel) {{
            const out = [];
            function walk(node) {{
                for (const c of node.children || []) {{
                    let match = false;
                    if (sel === 'input,select' && (c.tagName === 'INPUT' || c.tagName === 'SELECT')) match = true;
                    else if (sel === 'input[type="number"]' && c.tagName === 'INPUT' && c.type === 'number') match = true;
                    else if (sel === 'select.status-select' && c.tagName === 'SELECT' && c.classList.contains('status-select')) match = true;
                    else if (sel === 'select[name^="status_"]' && c.tagName === 'SELECT' && c.name.startsWith('status_')) match = true;
                    else if (sel === '.comp-row' && c.classList.contains('comp-row')) match = true;
                    else if (sel === '.dual-timer-avg' && c.classList.contains('dual-timer-avg')) match = true;
                    else if (sel === '.np-btn[data-val]' && c.classList.contains('np-btn') && c.dataset.val !== undefined) match = true;
                    else if (sel === '.quick-dnf' && c.classList.contains('quick-dnf')) match = true;
                    else if (sel === '.quick-scratch' && c.classList.contains('quick-scratch')) match = true;
                    else if (sel.startsWith('[name="') && c.name === sel.slice(7, -2)) match = true;
                    else if (sel.startsWith('select[name="') && c.tagName === 'SELECT' && c.name === sel.slice(13, -2)) match = true;
                    else if (sel.startsWith('input.reason-input[data-comp="') && c.classList.contains('reason-input') && c.dataset.comp === sel.slice(30, -2)) match = true;
                    if (match) out.push(c);
                    walk(c);
                }}
            }}
            walk(el);
            return out;
        }}
    }};
    return el;
}}

const body = makeEl('body');
const form = makeEl('form', {{id: 'heatEntryForm', dataset: {{heatForm: ''}}}});
const row = makeEl('tr', {{classes: ['comp-row'], dataset: {{compId: '{c1.id}'}}}});
const statusSel = makeEl('select', {{
    name: 'status_{c1.id}',
    classes: ['status-select'],
    dataset: {{comp: '{c1.id}'}},
    value: 'dnf'
}});
const reasonInp = makeEl('input', {{
    name: 'reason_{c1.id}',
    classes: ['reason-input'],
    dataset: {{comp: '{c1.id}'}},
    style: {{display: ''}}
}});
const quickDnfBtn = makeEl('button', {{classes: ['quick-dnf'], dataset: {{comp: '{c1.id}'}}}});
const quickScratchBtn = makeEl('button', {{classes: ['quick-scratch'], dataset: {{comp: '{c1.id}'}}}});
const markAllBtn = makeEl('button', {{id: 'markAllCompleteBtn'}});
const statusBox = makeEl('div', {{id: 'offlineStatusBox', classes: ['alert', 'd-none']}});
const netLabel = makeEl('small', {{id: 'netStatusLabel'}});
const tabletBtn = makeEl('button', {{id: 'tabletModeBtn'}});
const autoAdvTgl = makeEl('input', {{id: 'autoAdvanceToggle', type: 'checkbox'}});
const numpadToggle = makeEl('button', {{id: 'numpadToggleBtn'}});
const overlay = makeEl('div', {{id: 'numpadOverlay'}});
const npDisplay = makeEl('div', {{id: 'numpadDisplay'}});
const npLabel = makeEl('div', {{id: 'numpadLabel'}});

[statusSel, reasonInp, quickDnfBtn, quickScratchBtn].forEach(c => row.appendChild(c));
form.appendChild(row);
[form, markAllBtn, statusBox, netLabel, tabletBtn, autoAdvTgl, numpadToggle, overlay, npDisplay, npLabel]
    .forEach(c => body.appendChild(c));

const byId = {{
    heatEntryForm: form,
    syncPendingBtn: makeEl('button'),
    markAllCompleteBtn: markAllBtn,
    offlineStatusBox: statusBox,
    netStatusLabel: netLabel,
    tabletModeBtn: tabletBtn,
    autoAdvanceToggle: autoAdvTgl,
    numpadToggleBtn: numpadToggle,
    numpadOverlay: overlay,
    numpadDisplay: npDisplay,
    numpadLabel: npLabel,
    npCancel: makeEl('button'),
    npBackspace: makeEl('button'),
    npConfirm: makeEl('button')
}};
const docListeners = {{}};
const winListeners = {{}};
const lsMap = new Map();

const ctx = vm.createContext({{
    document: {{
        body,
        getElementById(id) {{ return byId[id] || null; }},
        querySelector(sel) {{ return body.querySelector(sel); }},
        querySelectorAll(sel) {{ return body.querySelectorAll(sel); }},
        addEventListener(t, fn) {{ (docListeners[t] ||= []).push(fn); }}
    }},
    window: {{
        isSecureContext: true,
        location: {{ search: '', pathname: '/' }},
        addEventListener(t, fn) {{ (winListeners[t] ||= []).push(fn); }},
        ProAmOfflineQueue: {{ key: 'k', read() {{ return []; }} }}
    }},
    navigator: {{ onLine: false }},
    localStorage: {{
        getItem(k) {{ return lsMap.has(k) ? lsMap.get(k) : null; }},
        setItem(k, v) {{ lsMap.set(k, String(v)); }},
        removeItem(k) {{ lsMap.delete(k); }}
    }},
    URLSearchParams,
    Event: class Event {{ constructor(type, opts = {{}}) {{ this.type = type; this.bubbles = Boolean(opts.bubbles); }} }},
    history: {{ replaceState() {{}} }},
    fetch: async () => ({{ ok: false, json: async () => ({{}}) }}),
    console
}});

vm.runInContext({json.dumps(enter_script)}, ctx, {{filename: 'enter_heat.quick.js'}});
(docListeners.DOMContentLoaded || []).forEach(fn => fn());

const cleanUnload = {{ defaultPrevented: false, returnValue: undefined, preventDefault() {{ this.defaultPrevented = true; }} }};
(winListeners.beforeunload || []).forEach(fn => fn(cleanUnload));
assert.equal(cleanUnload.defaultPrevented, false);

const kind = {json.dumps(action_kind)};
if (kind === 'quick_dnf') {{
    quickDnfBtn.dispatchEvent({{type: 'click'}});
    assert.equal(statusSel.value, 'dnf');
}} else if (kind === 'quick_scratch') {{
    quickScratchBtn.dispatchEvent({{type: 'click'}});
    assert.equal(statusSel.value, 'scratched');
}} else {{
    markAllBtn.dispatchEvent({{type: 'click'}});
    assert.equal(statusSel.value, 'completed');
    assert.equal(reasonInp.style.display, 'none');
}}

const dirtyUnload = {{ defaultPrevented: false, returnValue: undefined, preventDefault() {{ this.defaultPrevented = true; }} }};
(winListeners.beforeunload || []).forEach(fn => fn(dirtyUnload));
assert.equal(dirtyUnload.defaultPrevented, true, `expected beforeunload prompt after ${{kind}}`);
'''
    _run_node(node_script)


def test_repair_points_commits_audit_and_avoids_sqlite_write_lock():
    """Calling repair_points must not leave an open SQLite write transaction."""
    isolated_app, db_path = create_test_app()
    try:
        with isolated_app.app_context():
            admin = User(username=f'repair-admin-{uuid4().hex[:6]}', role=User.ROLE_ADMIN)
            admin.set_password('admin-pass-123')
            db.session.add(admin)
            tournament = Tournament(name='Repair Lock Regression', year=2026, status='setup')
            db.session.add(tournament)
            db.session.flush()
            event = make_event(
                db.session,
                tournament,
                'Underhand',
                event_type='pro',
                scoring_type='time',
                stand_type='underhand',
            )
            comp = make_pro_competitor(db.session, tournament, 'Lock Tester')
            heat = make_heat(
                db.session,
                event,
                competitors=[comp.id],
                stand_assignments={str(comp.id): 1},
            )
            db.session.commit()
            admin_id = admin.id
            tid, eid, hid, cid, heat_ver = (
                tournament.id, event.id, heat.id, comp.id, heat.version_id,
            )

        client = isolated_app.test_client()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(admin_id)

        r1 = client.post(f'/scoring/admin/repair-points/{tid}', data={})
        assert r1.status_code == 200
        payload = r1.get_json()
        assert payload['ok'] is True
        assert payload['tournament_name'] == 'Repair Lock Regression'

        # No uncommitted AuditLog / write transaction may remain on db.session.
        with isolated_app.app_context():
            assert not db.session().in_transaction()
            assert not db.session.new
            assert not db.session.dirty
            assert AuditLog.query.filter_by(
                action='points_cache_rebuilt',
                entity_type='tournament',
                entity_id=tid,
            ).count() == 1
            db.session.remove()

        # An independent SQLite connection must immediately acquire a write lock.
        conn = sqlite3.connect(db_path, timeout=0.1)
        try:
            conn.execute('BEGIN IMMEDIATE')
            conn.rollback()
        finally:
            conn.close()

        # A subsequent request performing a DB write must also succeed without lock contention.
        r2 = client.post(
            f'/scoring/{tid}/heat/{hid}/enter',
            data={
                'heat_version': str(heat_ver),
                f'status_{cid}': 'completed',
                f't1_run1_{cid}': '15.10',
                f't2_run1_{cid}': '15.30',
            },
            follow_redirects=False,
        )
        assert r2.status_code == 302
        with isolated_app.app_context():
            saved = EventResult.query.filter_by(event_id=eid, competitor_id=cid).one()
            assert float(saved.result_value) == pytest.approx(15.20)
    finally:
        with isolated_app.app_context():
            db.session.remove()
            db.engine.dispose()
        try:
            os.unlink(db_path)
        except OSError:
            pass
