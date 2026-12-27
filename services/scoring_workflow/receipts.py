"""Score submission receipt creation, verification, replay, and undo revocation."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Mapping
from uuid import UUID

from models import AuditLog, Event, EventResult, Heat, ScoreSubmissionReceipt, User
from services.scoring_workflow.partners import _normalize_competitor_ids

_PAYLOAD_TRANSPORT_FIELDS = frozenset({
    'csrf_token',
    'replay_token',
    'payload_sha256',
    'tournament_id',
    'heat_id',
})


def _form_pairs(form_data: Mapping[str, object]) -> list[tuple[str, str]]:
    """Return stable string pairs without losing MultiDict repeated values."""
    pairs: list[tuple[str, str]] = []
    if hasattr(form_data, 'lists'):
        for raw_key, raw_values in form_data.lists():  # type: ignore[attr-defined]
            key = str(raw_key)
            for raw_value in raw_values:
                pairs.append((key, str(raw_value or '')))
        return pairs
    for raw_key, raw_value in form_data.items():
        key = str(raw_key)
        if isinstance(raw_value, (list, tuple)):
            pairs.extend((key, str(value or '')) for value in raw_value)
        else:
            pairs.append((key, str(raw_value or '')))
    return pairs


def canonical_score_payload_sha256(
    form_data: Mapping[str, object],
    *,
    tournament_id: int,
    heat_id: int,
) -> str:
    """Hash the complete score payload while excluding transport credentials."""
    pairs = [
        (key, value)
        for key, value in _form_pairs(form_data)
        if key not in _PAYLOAD_TRANSPORT_FIELDS
    ]
    pairs.extend((
        ('heat_id', str(int(heat_id))),
        ('tournament_id', str(int(tournament_id))),
    ))
    canonical = json.dumps(
        sorted(pairs),
        ensure_ascii=False,
        separators=(',', ':'),
    )
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def heat_submission_identity(heat: Heat) -> str:
    """Return a lock-independent identity for one generated heat instance."""
    payload = {
        'event_id': heat.event_id,
        'flight_id': heat.flight_id,
        'flight_position': heat.flight_position,
        'heat_id': heat.id,
        'heat_number': heat.heat_number,
        'roster': heat.get_competitors(),
        'run_number': heat.run_number,
        'stands': heat.get_stand_assignments(),
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def heat_scoring_state_digest(
    heat: Heat,
    event: Event,
    results: object | None = None,
) -> str:
    """Hash score-relevant state without including the transient judge lock."""
    competitor_ids = _normalize_competitor_ids(heat.get_competitors())
    if results is None:
        rows = EventResult.query.filter(
            EventResult.event_id == event.id,
            EventResult.competitor_id.in_(competitor_ids),
            EventResult.competitor_type == event.event_type,
        ).all()
    else:
        rows = list(results)  # type: ignore[call-overload]

    result_fields = (
        'id',
        'competitor_id',
        'competitor_type',
        'version_id',
        'result_value',
        'result_unit',
        'run1_value',
        'run2_value',
        'run3_value',
        'best_run',
        'tiebreak_value',
        't1_run1',
        't2_run1',
        't1_run2',
        't2_run2',
        'status',
        'status_reason',
        'is_flagged',
        'throwoff_pending',
    )

    def _stable_value(value: object) -> object:
        if value is None or isinstance(value, (bool, int, str)):
            return value
        return str(value)

    payload = {
        'heat_identity': heat_submission_identity(heat),
        'heat_status': heat.status,
        'results': [
            {
                field: _stable_value(getattr(result, field))
                for field in result_fields
            }
            for result in sorted(
                rows,
                key=lambda result: (result.competitor_id, result.id or 0),
            )
        ],
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _normalized_request_id(form_data: Mapping[str, object]) -> str | None:
    raw = str(form_data.get('request_id') or '').strip()
    if not raw:
        return None
    try:
        return str(UUID(raw))
    except (TypeError, ValueError, AttributeError):
        return ''


def _receipt_public(receipt: ScoreSubmissionReceipt) -> dict:
    return {
        'request_id': receipt.request_id,
        'tournament_id': receipt.tournament_id,
        'heat_id': receipt.heat_id,
        'issuing_user_id': receipt.issuing_user_id,
        'payload_sha256': receipt.canonical_payload_sha256,
        'accepted': True,
    }


def _receipt_conflict(
    *,
    event_id: int,
    heat_id: int,
    code: str,
    message: str,
) -> dict:
    return {
        'ok': False,
        'category': 'error',
        'message': message,
        'error_code': code,
        'redirect_kind': 'heat_entry',
        'redirect_event_id': event_id,
        'redirect_heat_id': heat_id,
        'status_code': 409,
    }


def _outcome_from_receipt(
    receipt: ScoreSubmissionReceipt,
    *,
    tournament_id: int,
    heat_id: int,
    event_id: int,
    judge_user_id: int | None,
    payload_sha256: str,
) -> dict:
    if receipt.issuing_user_id is None:
        return _receipt_conflict(
            event_id=event_id,
            heat_id=heat_id,
            code='request_id_issuer_deleted',
            message=(
                'The account that issued this score request no longer exists. '
                'The retained request ID cannot be replayed.'
            ),
        )
    if (
        receipt.tournament_id != tournament_id
        or receipt.heat_id != heat_id
        or receipt.issuing_user_id != judge_user_id
    ):
        return _receipt_conflict(
            event_id=event_id,
            heat_id=heat_id,
            code='request_id_binding_mismatch',
            message=(
                'This score request ID is already bound to another user, '
                'tournament, or heat. The queued entry was not applied.'
            ),
        )
    if receipt.canonical_payload_sha256 != payload_sha256:
        return _receipt_conflict(
            event_id=event_id,
            heat_id=heat_id,
            code='request_id_payload_mismatch',
            message=(
                'This score request ID was already used with different values. '
                'The queued entry was not applied.'
            ),
        )
    outcome = dict(receipt.accepted_outcome_json or {})
    if outcome.get('receipt_revoked') is True:
        return _receipt_conflict(
            event_id=event_id,
            heat_id=heat_id,
            code='request_id_revoked',
            message=(
                'This score request was superseded by a heat undo. '
                'Reload the heat before entering a new score.'
            ),
        )
    outcome['receipt'] = _receipt_public(receipt)
    outcome['receipt_replayed'] = True
    return outcome


def _add_scoring_audit(
    action: str,
    entity_type: str,
    entity_id: int | None,
    *,
    judge_user_id: int | None,
    details: dict,
) -> None:
    """Add score audit evidence to the score transaction itself."""
    import services.scoring_workflow as _pkg

    actor_user_id = judge_user_id
    if actor_user_id is not None and _pkg.db.session.get(User, actor_user_id) is None:
        actor_user_id = None
    _pkg.db.session.add(AuditLog(
        actor_user_id=actor_user_id,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        details_json=json.dumps(details, sort_keys=True),
    ))


def _create_submission_receipt(
    *,
    request_id: str,
    tournament_id: int,
    heat_id: int,
    judge_user_id: int,
    payload_sha256: str,
    outcome: dict,
) -> ScoreSubmissionReceipt:
    import services.scoring_workflow as _pkg

    receipt = ScoreSubmissionReceipt(
        request_id=request_id,
        tournament_id=tournament_id,
        heat_id=heat_id,
        issuing_user_id=judge_user_id,
        canonical_payload_sha256=payload_sha256,
        accepted_outcome_json=outcome,
    )
    _pkg.db.session.add(receipt)
    return receipt


def revoke_heat_submission_receipts_for_undo(
    *,
    tournament_id: int,
    heat_id: int,
    event_id: int,
    judge_user_id: int | None,
) -> list[str]:
    """Supersede accepted request IDs in the same transaction as a heat undo."""
    import services.scoring_workflow as _pkg

    receipts = (
        ScoreSubmissionReceipt.query
        .filter_by(tournament_id=tournament_id, heat_id=heat_id)
        .with_for_update()
        .all()
    )
    revoked_at = datetime.now(timezone.utc).isoformat()
    revoked_request_ids: list[str] = []
    for receipt in receipts:
        accepted_outcome = dict(receipt.accepted_outcome_json or {})
        if accepted_outcome.get('receipt_revoked') is True:
            continue
        receipt.accepted_outcome_json = {
            'receipt_revoked': True,
            'reason': 'heat_undo',
            'revoked_at': revoked_at,
            'superseded_outcome': accepted_outcome,
        }
        revoked_request_ids.append(receipt.request_id)

    if revoked_request_ids:
        _pkg._add_scoring_audit(
            'score_submission_receipts_revoked',
            'heat',
            heat_id,
            judge_user_id=judge_user_id,
            details={
                'event_id': event_id,
                'request_ids': sorted(revoked_request_ids),
                'reason': 'heat_undo',
            },
        )
    _pkg._add_scoring_audit(
        'heat_undo',
        'heat',
        heat_id,
        judge_user_id=judge_user_id,
        details={
            'event_id': event_id,
            'judge_user_id': judge_user_id,
            'revoked_request_ids': sorted(revoked_request_ids),
        },
    )
    return revoked_request_ids
