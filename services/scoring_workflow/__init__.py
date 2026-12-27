"""Scoring workflow package with backward-compatible re-exports."""

from __future__ import annotations

import logging

import services.scoring_engine as engine
from database import db
from services.audit import log_action
from services.cache_invalidation import invalidate_tournament_caches
from services.flight_builder import (
    lock_tournament_schedule,
    serialize_sqlite_schedule_writer,
)
from services.scoring_workflow.finalization import finalize_event_results
from services.scoring_workflow.heat_submission import (
    _NON_FINISH_STATUSES,
    _capture_shadow_outcomes,
    _form_int,
    _missing_heat_results,
    _parse_dual_timer,
    _testing_mode_enabled,
    save_heat_results_submission,
)
from services.scoring_workflow.partners import (
    _normalize_competitor_ids,
    competitor_lookup_for_event,
    event_partner_pool,
    existing_results_for_event,
    resolve_partner_display_name,
)
from services.scoring_workflow.receipts import (
    _PAYLOAD_TRANSPORT_FIELDS,
    _add_scoring_audit,
    _create_submission_receipt,
    _form_pairs,
    _normalized_request_id,
    _outcome_from_receipt,
    _receipt_conflict,
    _receipt_public,
    canonical_score_payload_sha256,
    heat_scoring_state_digest,
    heat_submission_identity,
    revoke_heat_submission_receipts_for_undo,
)

logger = logging.getLogger(__name__)

__all__ = [
    'db',
    'engine',
    'lock_tournament_schedule',
    'serialize_sqlite_schedule_writer',
    'log_action',
    'invalidate_tournament_caches',
    'logger',
    '_PAYLOAD_TRANSPORT_FIELDS',
    '_NON_FINISH_STATUSES',
    '_form_pairs',
    'canonical_score_payload_sha256',
    'heat_submission_identity',
    'heat_scoring_state_digest',
    '_normalized_request_id',
    '_receipt_public',
    '_receipt_conflict',
    '_outcome_from_receipt',
    '_add_scoring_audit',
    '_create_submission_receipt',
    'revoke_heat_submission_receipts_for_undo',
    '_capture_shadow_outcomes',
    '_testing_mode_enabled',
    '_normalize_competitor_ids',
    'competitor_lookup_for_event',
    'event_partner_pool',
    'resolve_partner_display_name',
    'existing_results_for_event',
    '_form_int',
    '_parse_dual_timer',
    '_missing_heat_results',
    'save_heat_results_submission',
    'finalize_event_results',
]
