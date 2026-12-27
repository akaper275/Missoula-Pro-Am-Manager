"""Tests for Requirement R1 Milestone M3 (scheduling, flights, marks, rankings)."""

from __future__ import annotations

import hashlib
import io
import json
import re
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from database import db
from models import (
    CompetitorExternalIdentity,
    Flight,
    ShadowReceiptRevision,
    WoodConfig,
)
from services.shadow_context import _NAMESPACED_RE
from services.shadow_handicap_state import transition_shadow_run
from services.shadow_operator import build_shadow_schedule_fingerprint
from services.strathmark_shadow import _ledger_request_id, prepare_shadow_run
from tests.conftest import (
    make_event,
    make_event_result,
    make_heat,
    make_pro_competitor,
    make_tournament,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_extra_js_not_nested_inside_content_in_scheduling_templates():
    for rel in (
        "templates/scheduling/events.html",
        "templates/scheduling/setup_events.html",
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        content_start = text.index("{% block content %}")
        extra_js_start = text.index("{% block extra_js %}")
        before_extra = text[content_start:extra_js_start]
        assert "{% endblock %}" in before_extra, f"{rel} nests extra_js inside content"


def test_scheduling_events_and_setup_render_extra_js_once(db_session, auth_client):
    tournament = make_tournament(db_session, year=2027)
    db_session.flush()

    events_resp = auth_client.get(f"/scheduling/{tournament.id}/events")
    assert events_resp.status_code == 200
    events_html = events_resp.get_data(as_text=True)
    assert events_html.count("function loadPreflight()") == 1

    setup_resp = auth_client.get(f"/scheduling/{tournament.id}/events/setup")
    assert setup_resp.status_code == 200
    setup_html = setup_resp.get_data(as_text=True)
    assert setup_html.count("var sentinel = document.querySelector") == 1


def test_handicap_formula_copy_matches_common_finish_contract(db_session, auth_client):
    import services.mark_assignment as ma

    doc = (ma.__doc__ or "").lower()
    assert "raw cutting duration" in doc
    assert "subtracted" not in doc

    tournament = make_tournament(db_session, year=2027)
    event = make_event(
        db_session,
        tournament,
        name="Underhand",
        event_type="pro",
        gender="M",
        stand_type="underhand",
        scoring_type="time",
        is_handicap=True,
    )
    db_session.flush()

    resp = auth_client.get(f"/scheduling/{tournament.id}/events/{event.id}/assign-marks")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "raw cutting duration + start mark" in html
    assert "raw time &minus; start mark" not in html
    assert "raw time - start mark" not in html


def test_build_flights_estimator_keeps_nonzero_total_heats(db_session, auth_client):
    tournament = make_tournament(db_session, year=2027)
    event = make_event(
        db_session,
        tournament,
        name="Underhand",
        event_type="pro",
        gender="M",
        stand_type="underhand",
        scoring_type="time",
    )
    comps = [make_pro_competitor(db_session, tournament, f"Cutter {i}", "M") for i in range(4)]
    make_heat(db_session, event, heat_number=1, competitors=[c.id for c in comps[:2]])
    make_heat(db_session, event, heat_number=2, competitors=[c.id for c in comps[2:]])
    db_session.flush()

    source = (REPO_ROOT / "templates/pro/build_flights.html").read_text(encoding="utf-8")
    assert "{% set total_heats = 0 %}" not in source

    resp = auth_client.get(f"/scheduling/{tournament.id}/flights/build")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "var totalHeats = 2;" in html
    assert '<span class="fw-semibold">2</span> total heats.' in html


def test_assign_marks_ui_demotes_ollama_shows_provenance_and_fuzzy_csv_match(
    db_session, auth_client, monkeypatch
):
    from services.mark_assignment import parse_marks_csv

    tournament = make_tournament(db_session, year=2027)
    event = make_event(
        db_session,
        tournament,
        name="Standing Block",
        event_type="pro",
        gender="M",
        stand_type="standing_block",
        scoring_type="time",
        is_handicap=True,
    )
    c1 = make_pro_competitor(db_session, tournament, "Alice Timber", "M")
    c2 = make_pro_competitor(db_session, tournament, "Bob Sawman", "M")
    r1 = make_event_result(db_session, event, c1)
    r1.handicap_factor = 4.0
    r1.predicted_time = 42.5
    r1.mark_assigned_at = datetime(2027, 5, 1, 10, 0, 0)
    r2 = make_event_result(db_session, event, c2)
    db_session.flush()

    monkeypatch.setattr("routes.scheduling.assign_marks.strathmark_is_configured", lambda: True)
    page = auth_client.get(f"/scheduling/{tournament.id}/events/{event.id}/assign-marks")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "Advanced: Live STRATHMARK Query" in html
    assert 'class="btn btn-outline-secondary btn-sm">\n                    Assign Marks via STRATHMARK' in html
    assert "/strathmark/" in html or "STRATHMARK Sync Status" in html
    assert "42.50s" in html
    assert "STRATHMARK" in html
    assert "Unreviewed" in html

    # Fuzzy match suggestions for a typo in CSV name
    csv_bytes = b"competitor_name,proposed_mark\nAlice Timbre,6.5\n"
    rows, errors = parse_marks_csv(io.BytesIO(csv_bytes), [r1, r2])
    assert errors == []
    assert rows[0]["matched_result_id"] is None
    assert rows[0]["suggestions"]
    assert rows[0]["suggestions"][0]["result_id"] == r1.id
    assert rows[0]["suggestions"][0]["score"] >= 0.72

    preview = auth_client.post(
        f"/scheduling/{tournament.id}/events/{event.id}/assign-marks",
        data={
            "action": "upload_csv",
            "marks_csv": (io.BytesIO(csv_bytes), "marks.csv"),
        },
        content_type="multipart/form-data",
    )
    assert preview.status_code == 200
    preview_html = preview.get_data(as_text=True)
    assert 'name="csv_assign_result_0"' in preview_html
    assert 'name="csv_assign_mark_0"' in preview_html
    assert "Suggested: Alice Timber" in preview_html

    with patch.object(db.session, "commit", side_effect=db.session.flush):
        confirmed = auth_client.post(
            f"/scheduling/{tournament.id}/events/{event.id}/assign-marks",
            data={
                "action": "confirm_csv",
                "csv_assign_result_0": str(r2.id),
                "csv_assign_mark_0": "8.2",
            },
            follow_redirects=False,
        )
    assert confirmed.status_code == 302
    assert r2.handicap_factor == 8.2
    assert r2.mark_assigned_at is not None


def test_shadow_marks_names_diagnostics_review_all_and_normalized_pickers(
    db_session, auth_client, admin_user
):
    from tests.test_strathmark_shadow_adapter import _receipt_response

    tournament = make_tournament(db_session, year=2027)
    event = make_event(
        db_session,
        tournament,
        name="Standing Block",
        event_type="pro",
        gender="M",
        stand_type="standing_block",
        scoring_type="time",
        is_handicap=True,
    )
    event.handicap_authority_mode = "shadow"
    c1 = make_pro_competitor(db_session, tournament, "Clara Cedar", "M", events=[event.name])
    c2 = make_pro_competitor(db_session, tournament, "Dan Pine", "M", events=[event.name])
    make_event_result(db_session, event, c1)
    make_event_result(db_session, event, c2)
    ext_ids = []
    for idx, comp in enumerate((c1, c2), start=1):
        ext_id = f"strathmark:competitor:m3-{idx}"
        ext_ids.append(ext_id)
        db_session.add(
            CompetitorExternalIdentity(
                competitor_uid=comp.uid,
                namespace="strathmark",
                external_id=ext_id,
                status="reviewed",
                reviewed_by_id=admin_user.id,
            )
        )
    db_session.add(
        WoodConfig(
            tournament_id=tournament.id,
            config_key="block_standing_pro_M",
            species="Western White Pine",
            size_value=13.0,
            size_unit="in",
        )
    )
    make_heat(db_session, event, heat_number=1, competitors=[c1.id, c2.id])
    db_session.flush()

    run = prepare_shadow_run(
        event,
        actor=admin_user,
        prediction_as_of=date(2027, 5, 8),
        schedule_fingerprint=build_shadow_schedule_fingerprint(event),
        observation_schema_version="strathmark.shadow-observation-fingerprint.v1",
        observation_fingerprint="2" * 64,
    )
    transition_shadow_run(
        run,
        expected_version=1,
        lifecycle="preflight-approved",
        actor_id=admin_user.id,
        reason_code="preflight_approved",
    )
    core = _receipt_response(run, ext_ids)["receipt"]["core"]
    core["predictions"][0]["source"] = "ml_ensemble"
    core["predictions"][0]["warnings"] = ["Sparse spring data"]
    core["evidence_diagnostics"][0]["included_rows"] = 5
    core["evidence_diagnostics"][0]["total_rows"] = 6
    core["evidence_diagnostics"][0]["excluded_rows"] = 1
    core_json = json.dumps(core, sort_keys=True, separators=(",", ":"))
    run.receipts.append(
        ShadowReceiptRevision(
            revision=1,
            schema_version=core["schema_version"],
            core_json=core_json,
            core_sha256=hashlib.sha256(core_json.encode()).hexdigest(),
            prediction_count=2,
            ledger_request_id=_ledger_request_id(run.consumer_id, run.request_id),
        )
    )
    run.active_input_fingerprint = core["active_input"]["fingerprint"]
    transition_shadow_run(
        run,
        expected_version=2,
        lifecycle="calculated",
        actor_id=admin_user.id,
        reason_code="trusted_receipt_recorded",
    )
    db_session.flush()

    url = f"/scheduling/{tournament.id}/events/{event.id}/shadow-marks"
    with patch(
        "routes.scheduling.shadow_marks._remote_status",
        return_value={"local_trust": "recorded", "receipt_freshness": "current", "receipt_readiness": "ready"},
    ):
        resp = auth_client.get(url)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    # Competitor display names, model tier, sample size, Review All, outlier flags
    assert "Clara Cedar" in html
    assert "Dan Pine" in html
    assert "ml_ensemble" in html
    assert "5/6 cuts" in html
    assert "Sparse spring data" in html
    assert "Outlier / Low Evidence" in html
    assert 'data-action="shadow-review-all"' in html

    # Context pickers are <select> controls with valid namespaced URNs
    assert '<select class="form-select" id="venue-code" name="venue_code"' in html
    assert '<select class="form-select" id="material-id" name="material_id"' in html
    assert '<select class="form-select" id="entrant-run-id" name="entrant_run_id"' in html
    expected_material_urn = f"missoula:material:{tournament.id}:standing_block"
    assert _NAMESPACED_RE.fullmatch(expected_material_urn)
    assert expected_material_urn in html

    # Exact 9 POST forms with csrf_token preserved
    post_forms = re.findall(
        r'<form\b[^>]*method="post"[^>]*>.*?</form>',
        (REPO_ROOT / "templates/scheduling/shadow_marks.html").read_text(encoding="utf-8"),
        flags=re.DOTALL | re.IGNORECASE,
    )
    assert len(post_forms) == 9
    assert all('name="csrf_token"' in f for f in post_forms)


def test_flights_page_exposes_drag_feedback_meta_and_event_scoped_bin(db_session, auth_client):
    tournament = make_tournament(db_session, year=2027)
    e1 = make_event(
        db_session,
        tournament,
        name="Underhand",
        event_type="pro",
        gender="M",
        stand_type="underhand",
        scoring_type="time",
    )
    c1 = make_pro_competitor(
        db_session,
        tournament,
        "Gear One",
        "M",
        events=[e1.name],
        gear_sharing={str(e1.id): "Gear Two"},
    )
    c2 = make_pro_competitor(
        db_session,
        tournament,
        "Gear Two",
        "M",
        events=[e1.name],
        gear_sharing={str(e1.id): "Gear One"},
    )
    flight = Flight(tournament_id=tournament.id, flight_number=1, status="pending")
    db_session.add(flight)
    db_session.flush()
    h1 = make_heat(db_session, e1, heat_number=1, competitors=[c1.id])
    h2 = make_heat(db_session, e1, heat_number=2, competitors=[c2.id])
    h1.flight_id = flight.id
    h1.flight_position = 1
    h2.flight_id = flight.id
    h2.flight_position = 2
    db_session.flush()

    resp = auth_client.get(f"/scheduling/{tournament.id}/flights")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "DRAG_FEEDBACK_META" in html
    assert str(c2.id) in html
    assert "evaluateScheduleRestGaps" in html
    assert "drag-gear-conflict" in html
    assert "Number(i.event_id) === Number(item.event_id)" in html
    assert "binKeys.has(evId + ':' + cid)" in html


def test_ability_rankings_has_keyboard_and_button_reordering(db_session, auth_client):
    tournament = make_tournament(db_session, year=2027)
    event = make_event(
        db_session,
        tournament,
        name="Underhand",
        event_type="pro",
        gender="M",
        stand_type="underhand",
        scoring_type="time",
    )
    make_pro_competitor(db_session, tournament, "Rank Alpha", "M", events=[event.name])
    make_pro_competitor(db_session, tournament, "Rank Beta", "M", events=[event.name])
    db_session.flush()

    resp = auth_client.get(f"/scheduling/{tournament.id}/pro/ability-rankings")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'data-move="up"' in html
    assert 'data-move="down"' in html
    assert 'data-move="toggle-zone"' in html
    assert 'tabindex="0"' in html
    assert "moveRankItem" in html
    assert "ArrowUp" in html and "ArrowDown" in html
