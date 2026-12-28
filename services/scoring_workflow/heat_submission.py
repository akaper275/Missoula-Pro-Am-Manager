"""Heat score submission validation, persistence, and auto-finalization."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Mapping

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

import strings as text
from models import Event, EventResult, Heat, ScoreSubmissionReceipt, User
from services.flight_builder import serialize_sqlite_schedule_writer
from services.scoring_workflow.partners import _normalize_competitor_ids
from services.scoring_workflow.receipts import (
    _normalized_request_id,
    _receipt_conflict,
    _receipt_public,
)

logger = logging.getLogger(__name__)

_NON_FINISH_STATUSES = frozenset({'dnf', 'dq', 'scratched'})


def _capture_shadow_outcomes(event: Event, judge_user_id: int | None) -> None:
    from services.shadow_settlement import capture_shadow_outcome_revisions

    capture_shadow_outcome_revisions(event, actor_id=judge_user_id)


def _testing_mode_enabled() -> bool:
    """Allow legacy unit forms to omit the production heat-instance token."""
    from flask import current_app

    return bool(current_app.testing)


def _form_int(form_data: Mapping[str, object], key: str) -> int | None:
    raw = form_data.get(key)
    if raw in (None, ''):
        return None
    try:
        return int(raw)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None


def _parse_dual_timer(
    form_data: Mapping[str, object],
    comp_id: int,
    run_suffix: str,
    invalid: list[tuple[int, object]],
) -> tuple[float | None, float | None, float | None]:
    raw_t1 = form_data.get(f't1_{run_suffix}_{comp_id}')
    raw_t2 = form_data.get(f't2_{run_suffix}_{comp_id}')

    def _try_parse(raw: object) -> float | None:
        if raw in (None, ''):
            return None
        try:
            val = float(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            invalid.append((comp_id, raw))
            return None
        if val < 0:
            invalid.append((comp_id, raw))
            return None
        return val

    t1 = _try_parse(raw_t1)
    t2 = _try_parse(raw_t2)
    if t1 is not None and t2 is not None:
        return (t1, t2, (t1 + t2) / 2.0)
    return (t1, t2, None)


def _missing_heat_results(heat: Heat, event: Event, results_by_comp: dict) -> list[int]:
    """Find unaccounted entrants, checking the physical run rather than best time."""
    missing = []
    for competitor_id in _normalize_competitor_ids(heat.get_competitors()):
        result = results_by_comp.get(competitor_id)
        if result is None or result.status == 'pending':
            missing.append(competitor_id)
        elif result.status in ('completed', 'partial') and event.requires_dual_runs:
            # One watch accounts for this run only; a prior run's partial
            # cannot stand in for an entirely unentered current run.
            run = 'run2' if heat.run_number == 2 else 'run1'
            if all(getattr(result, field) is None for field in (
                f'{run}_value', f't1_{run}', f't2_{run}',
            )):
                missing.append(competitor_id)
        elif result.status == 'completed' and result.result_value is None:
            missing.append(competitor_id)
    return missing


def _validate_pre_lock_submission(
    *,
    tournament_id: int,
    original_heat_id: int,
    original_event_id: int,
    form_data: Mapping[str, object],
    judge_user_id: int | None,
) -> tuple[str | None, str, dict | None]:
    import services.scoring_workflow as _pkg

    request_id = _normalized_request_id(form_data)
    if request_id == '':
        return (
            request_id,
            '',
            {
                'ok': False,
                'category': 'error',
                'message': 'Score request ID must be a valid UUID.',
                'error_code': 'request_id_invalid',
                'redirect_kind': 'heat_entry',
                'redirect_event_id': original_event_id,
                'redirect_heat_id': original_heat_id,
                'status_code': 400,
            },
        )
    if request_id and judge_user_id is None:
        return (
            request_id,
            '',
            {
                'ok': False,
                'category': 'error',
                'message': 'Login is required to submit an offline score request.',
                'error_code': 'session_required',
                'redirect_kind': 'heat_entry',
                'redirect_event_id': original_event_id,
                'redirect_heat_id': original_heat_id,
                'status_code': 401,
            },
        )

    posted_issuer = _form_int(form_data, 'issuer_user_id')
    payload_sha256 = _pkg.canonical_score_payload_sha256(
        form_data,
        tournament_id=tournament_id,
        heat_id=original_heat_id,
    )
    posted_payload_sha256 = str(form_data.get('payload_sha256') or '').strip()
    if posted_payload_sha256 and posted_payload_sha256 != payload_sha256:
        return (
            request_id,
            payload_sha256,
            _receipt_conflict(
                event_id=original_event_id,
                heat_id=original_heat_id,
                code='payload_fingerprint_mismatch',
                message='The queued score payload fingerprint does not match its values.',
            ),
        )

    if request_id:
        existing_receipt = _pkg.db.session.get(ScoreSubmissionReceipt, request_id)
        if existing_receipt is not None:
            return (
                request_id,
                payload_sha256,
                _pkg._outcome_from_receipt(
                    existing_receipt,
                    tournament_id=tournament_id,
                    heat_id=original_heat_id,
                    event_id=original_event_id,
                    judge_user_id=judge_user_id,
                    payload_sha256=payload_sha256,
                ),
            )
    if posted_issuer is not None and posted_issuer != judge_user_id:
        return (
            request_id,
            payload_sha256,
            {
                'ok': False,
                'category': 'error',
                'message': 'This queued score belongs to another user.',
                'error_code': 'authorization_denied',
                'redirect_kind': 'heat_entry',
                'redirect_event_id': original_event_id,
                'redirect_heat_id': original_heat_id,
                'status_code': 403,
            },
        )
    return request_id, payload_sha256, None


def _validate_heat_and_locks(
    *,
    heat: Heat | None,
    event: Event | None,
    original_event_id: int,
    original_heat_id: int,
    form_data: Mapping[str, object],
    judge_user_id: int | None,
) -> tuple[list[int], dict | None]:
    import services.scoring_workflow as _pkg

    if heat is None or event is None or heat.event_id != event.id:
        return (
            [],
            {
                'ok': False,
                'category': 'warning',
                'message': (
                    'This heat was replaced while the schedule was being rebuilt. '
                    'Reload the current schedule before entering results.'
                ),
                'redirect_kind': 'event_results',
                'redirect_event_id': original_event_id,
                'redirect_heat_id': original_heat_id,
                'status_code': 409,
            },
        )

    if heat.is_locked() and heat.locked_by_user_id != (judge_user_id or -1):
        lock_owner = _pkg.db.session.get(User, heat.locked_by_user_id)
        owner_name = (
            lock_owner.username
            if lock_owner is not None
            else f'User #{heat.locked_by_user_id}'
        )
        return (
            [],
            {
                'ok': False,
                'category': 'warning',
                'message': (
                    f'Heat is currently being edited by {owner_name}. '
                    'Your submission was not saved.'
                ),
                'error_code': 'heat_locked',
                'redirect_kind': 'heat_entry',
                'redirect_event_id': event.id,
                'redirect_heat_id': heat.id,
                'status_code': 423,
            },
        )

    posted_identity = form_data.get('heat_identity')
    current_identity = _pkg.heat_submission_identity(heat)
    if posted_identity is not None or not _pkg._testing_mode_enabled():
        if not posted_identity or posted_identity != current_identity:
            return (
                [],
                {
                    'ok': False,
                    'category': 'warning',
                    'message': (
                        'This scoring form belongs to an older heat instance. '
                        'Reload the current heat before entering results.'
                    ),
                    'redirect_kind': 'heat_entry',
                    'redirect_event_id': event.id,
                    'redirect_heat_id': heat.id,
                    'status_code': 409,
                },
            )
    competitor_ids = _normalize_competitor_ids(heat.get_competitors())
    posted_state_digest = str(form_data.get('scoring_state_digest') or '')
    if posted_state_digest or not _pkg._testing_mode_enabled():
        if posted_state_digest != _pkg.heat_scoring_state_digest(heat, event):
            return (
                competitor_ids,
                {
                    'ok': False,
                    'category': 'error',
                    'message': (
                        'This heat or its scores changed in another session. '
                        'Reload and reconcile before saving.'
                    ),
                    'error_code': 'scoring_state_changed',
                    'redirect_kind': 'heat_entry',
                    'redirect_event_id': event.id,
                    'redirect_heat_id': heat.id,
                    'status_code': 409,
                },
            )
    else:
        posted_version = _form_int(form_data, 'heat_version')
        if posted_version is None or posted_version != heat.version_id:
            return (
                competitor_ids,
                {
                    'ok': False,
                    'category': 'error',
                    'message': (
                        'This heat changed in another session. '
                        'Reload and re-enter results.'
                    ),
                    'redirect_kind': 'heat_entry',
                    'redirect_event_id': event.id,
                    'redirect_heat_id': heat.id,
                    'status_code': 409,
                },
            )
    return competitor_ids, None


def _apply_competitor_score_updates(
    *,
    heat: Heat,
    event: Event,
    competitor_ids: list[int],
    form_data: Mapping[str, object],
    judge_user_id: int | None,
    result_by_comp: dict[int, EventResult],
    comp_lookup: dict[int, object],
    partner_pool: dict[int, object],
) -> tuple[int, list[tuple[int, object]]]:
    import services.scoring_workflow as _pkg

    changes = 0
    invalid: list[tuple[int, object]] = []
    is_dual_timer_event = (
        event.scoring_type in ('time', 'distance')
        and not event.requires_triple_runs
    )

    def result_for_competitor(comp_id: int) -> EventResult:
        result = result_by_comp.get(comp_id)
        if result is None:
            comp = comp_lookup.get(comp_id)
            comp_display_name = getattr(comp, 'display_name', None)
            result = EventResult(
                event_id=event.id,
                competitor_id=comp_id,
                competitor_type=event.event_type,
                competitor_name=str(comp_display_name) if comp_display_name else f'Unknown ({comp_id})',
            )
            _pkg.db.session.add(result)
            result_by_comp[comp_id] = result
        return result

    for comp_id in competitor_ids:
        status = str(form_data.get(f'status_{comp_id}', 'completed') or 'completed')
        run_suffix = 'run2' if (event.requires_dual_runs and heat.run_number == 2) else 'run1'
        primary_fields = (
            (f't1_{run_suffix}_{comp_id}', f't2_{run_suffix}_{comp_id}')
            if is_dual_timer_event else (f'result_{comp_id}',)
        )

        if status in _NON_FINISH_STATUSES and all(
            form_data.get(field) in (None, '') for field in primary_fields
        ):
            # A non-finish is a result even when no measurement was taken.
            # Preserve any earlier measurements when changing its status.
            result = result_for_competitor(comp_id)
        elif is_dual_timer_event:
            t1, t2, average = _parse_dual_timer(form_data, comp_id, run_suffix, invalid)
            if t1 is None and t2 is None:
                continue

            result = result_for_competitor(comp_id)

            if run_suffix == 'run1':
                result.t1_run1 = t1
                result.t2_run1 = t2
            else:
                result.t1_run2 = t1
                result.t2_run2 = t2

            if average is not None:
                if event.requires_dual_runs:
                    if heat.run_number == 1:
                        result.run1_value = average
                    else:
                        result.run2_value = average
                    result.calculate_best_run(event.scoring_order)
                else:
                    result.result_value = average
                    result.run1_value = average
            elif status == 'completed':
                status = 'partial'

        elif event.requires_triple_runs:
            raw = form_data.get(f'result_{comp_id}')
            if not raw:
                continue
            try:
                parsed = float(raw)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                invalid.append((comp_id, raw))
                continue
            if parsed < 0:
                invalid.append((comp_id, raw))
                continue

            result = result_for_competitor(comp_id)

            run_slot = form_data.get(f'run_slot_{comp_id}', '1')
            if run_slot == '2':
                result.run2_value = parsed
            elif run_slot == '3':
                result.run3_value = parsed
            else:
                result.run1_value = parsed

            for slot, field in [('2', f'result2_{comp_id}'), ('3', f'result3_{comp_id}')]:
                raw2 = form_data.get(field)
                if not raw2:
                    continue
                try:
                    v = float(raw2)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    continue
                if slot == '2':
                    result.run2_value = v
                else:
                    result.run3_value = v
            result.calculate_cumulative_score()

        else:
            raw = form_data.get(f'result_{comp_id}')
            if not raw:
                continue
            try:
                parsed = float(raw)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                invalid.append((comp_id, raw))
                continue

            result = result_for_competitor(comp_id)
            result.result_value = parsed

        if event.is_hard_hit:
            raw_tb = form_data.get(f'tiebreak_{comp_id}')
            if raw_tb:
                try:
                    result.tiebreak_value = float(raw_tb)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    pass

        # Pair identity, on BOTH the create and the update path.
        # Guarded on a truthy derivation: a resolution failure must leave a
        # good imported value in place rather than blanking it.
        if event.is_partnered:
            derived = _pkg.resolve_partner_display_name(
                event,
                comp_lookup.get(comp_id) or partner_pool.get(comp_id),
                partner_pool,
            )
            if derived:
                result.partner_name = derived

        result.status = status
        raw_reason = str(form_data.get(f'reason_{comp_id}', '') or '').strip()
        if status in ('scratched', 'dnf', 'dq'):
            result.status_reason = raw_reason or None
        else:
            result.status_reason = None

        if result.id:
            _pkg._add_scoring_audit(
                'score_edited',
                'event_result',
                result.id,
                judge_user_id=judge_user_id,
                details={
                    'event_id': event.id,
                    'heat_id': heat.id,
                    'new_value': result.result_value,
                    'judge_user_id': judge_user_id,
                },
            )
            if event.is_finalized:
                event.is_finalized = False
                event.status = 'in_progress'

        changes += 1

    return changes, invalid


def _build_submission_outcome(
    *,
    event: Event,
    heat: Heat,
    undo_token: dict,
    finalize_failed: bool,
    missing_names: list[str],
    finalize_deferred: bool,
    partial_names: list[str],
    invalid: list[tuple[int, object]],
) -> dict:
    if finalize_failed:
        return {
            'ok': True,
            'category': 'warning',
            'message': ('Heat saved, but auto-finalization failed. The event '
                        'results page will let you retry - your timer values '
                        'are safe.'),
            'redirect_kind': 'event_results',
            'redirect_event_id': event.id,
            'redirect_heat_id': heat.id,
            'status_code': 200,
            'undo_heat_id': heat.id,
            'undo_token': undo_token,
        }
    if missing_names:
        shown = ', '.join(missing_names[:5])
        more = f' (+{len(missing_names) - 5} more)' if len(missing_names) > 5 else ''
        return {
            'ok': True,
            'category': 'warning',
            'message': (
                f'Heat saved. Scoring is incomplete for: {shown}{more}. '
                'Enter their results or record DNF, DQ, or scratched before '
                'completing the heat and finalizing the event.'
            ),
            'redirect_kind': 'event_results',
            'redirect_event_id': event.id,
            'redirect_heat_id': heat.id,
            'status_code': 200,
            'undo_heat_id': heat.id,
            'undo_token': undo_token,
        }
    if finalize_deferred:
        shown = ', '.join(partial_names[:5])
        more = (f' (+{len(partial_names) - 5} more)'
                if len(partial_names) > 5 else '')
        extra = (f' {len(invalid)} invalid value(s) were also skipped.'
                 if invalid else '')
        return {
            'ok': True,
            'category': 'warning',
            'message': (f'Heat saved. The event was NOT finalized because '
                        f'{len(partial_names)} result(s) still have only one '
                        f'timer entered: {shown}{more}. Enter the second timer '
                        f'and save again to finalize, or set them to DNF if '
                        f'the time is gone.{extra}'),
            'redirect_kind': 'event_results',
            'redirect_event_id': event.id,
            'redirect_heat_id': heat.id,
            'status_code': 200,
            'undo_heat_id': heat.id,
            'undo_token': undo_token,
        }
    if invalid:
        return {
            'ok': True,
            'category': 'warning',
            'message': f'Heat saved with {len(invalid)} invalid value(s) skipped.',
            'redirect_kind': 'event_results',
            'redirect_event_id': event.id,
            'redirect_heat_id': heat.id,
            'status_code': 200,
            'undo_heat_id': heat.id,
            'undo_token': undo_token,
        }
    return {
        'ok': True,
        'category': 'success',
        'message': text.FLASH['heat_saved'],
        'redirect_kind': 'event_results',
        'redirect_event_id': event.id,
        'redirect_heat_id': heat.id,
        'status_code': 200,
        'undo_heat_id': heat.id,
        'undo_token': undo_token,
    }


@serialize_sqlite_schedule_writer
def save_heat_results_submission(
    *,
    tournament_id: int,
    heat: Heat,
    event: Event,
    form_data: Mapping[str, object],
    judge_user_id: int | None,
) -> dict:
    # Scoring and schedule rebuilds share this parent lock. A rebuild that
    # starts second must observe the completed heat and fail closed instead of
    # clearing the placement while the judge is saving it.
    import services.scoring_workflow as _pkg

    original_heat_id = heat.id
    original_event_id = event.id
    request_id, payload_sha256, early_outcome = _validate_pre_lock_submission(
        tournament_id=tournament_id,
        original_heat_id=original_heat_id,
        original_event_id=original_event_id,
        form_data=form_data,
        judge_user_id=judge_user_id,
    )
    if early_outcome is not None:
        return early_outcome

    _pkg.lock_tournament_schedule(tournament_id)
    # A matching request can commit while this transaction waits for the
    # tournament writer lock. Recheck after acquiring the lock so the waiting
    # duplicate receives the durable outcome instead of a transient stale-form
    # conflict caused by the first request's heat update.
    if request_id:
        committed_receipt = _pkg.db.session.get(ScoreSubmissionReceipt, request_id)
        if committed_receipt is not None:
            return _pkg._outcome_from_receipt(
                committed_receipt,
                tournament_id=tournament_id,
                heat_id=original_heat_id,
                event_id=original_event_id,
                judge_user_id=judge_user_id,
                payload_sha256=payload_sha256,
            )
    locked_heat = (
        Heat.query
        .filter_by(id=original_heat_id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
    locked_event = (
        Event.query
        .filter_by(id=original_event_id, tournament_id=tournament_id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
    competitor_ids, validation_error = _validate_heat_and_locks(
        heat=locked_heat,
        event=locked_event,
        original_event_id=original_event_id,
        original_heat_id=original_heat_id,
        form_data=form_data,
        judge_user_id=judge_user_id,
    )
    if validation_error is not None:
        return validation_error
    assert locked_heat is not None and locked_event is not None

    result_by_comp = _pkg.existing_results_for_event(locked_event, competitor_ids)
    comp_lookup = _pkg.competitor_lookup_for_event(locked_event, competitor_ids)
    from services.mark_assignment import get_unreviewed_handicap_competitor_ids

    unreviewed_mark_ids = get_unreviewed_handicap_competitor_ids(locked_event, competitor_ids)
    if unreviewed_mark_ids:
        names = ', '.join(
            str(getattr(comp_lookup.get(competitor_id), 'display_name', str(competitor_id)))
            for competitor_id in unreviewed_mark_ids[:5]
        )
        suffix = f' (+{len(unreviewed_mark_ids) - 5} more)' if len(unreviewed_mark_ids) > 5 else ''
        return {
            'ok': False,
            'category': 'error',
            'message': (
                'Scoring is blocked until handicap marks are reviewed for: '
                f'{names}{suffix}.'
            ),
            'redirect_kind': 'mark_assignment',
            'redirect_event_id': locked_event.id,
            'redirect_heat_id': locked_heat.id,
            'status_code': 409,
        }

    # One extra query, only for partnered events, only on a heat save.  See
    # event_partner_pool for why the heat-local pool cannot be reused here.
    partner_pool = _pkg.event_partner_pool(locked_event) if locked_event.is_partnered else {}

    try:
        changes, invalid = _apply_competitor_score_updates(
            heat=locked_heat,
            event=locked_event,
            competitor_ids=competitor_ids,
            form_data=form_data,
            judge_user_id=judge_user_id,
            result_by_comp=result_by_comp,
            comp_lookup=comp_lookup,
            partner_pool=partner_pool,
        )

        if changes == 0:
            return {
                'ok': False,
                'category': 'warning',
                'message': 'No result values were entered; heat remains pending.',
                'redirect_kind': 'heat_entry',
                'redirect_event_id': locked_event.id,
                'redirect_heat_id': locked_heat.id,
                'status_code': 400,
            }

        missing_current_ids = _pkg._missing_heat_results(locked_heat, locked_event, result_by_comp)
        locked_heat.status = 'in_progress' if missing_current_ids else 'completed'
        locked_heat.release_lock(judge_user_id or 0)

        # Deferring auto-finalize on partial dual-timer rows ensures a partial
        # competitor is never silently finalized at 0.00 points.
        _pkg.db.session.flush()
        event_results = locked_event.results.all()
        partial_rows = [r for r in event_results if r.status == 'partial']
        # Read the names now, while the objects are live. commit() expires
        # them and the caller formats this message after the commit.
        partial_names = [
            r.competitor_name or f'competitor {r.competitor_id}'
            for r in partial_rows
        ]

        event_heats = locked_event.heats.all()
        all_heats_complete = all(h.status == 'completed' for h in event_heats)
        event_result_map = {
            r.competitor_id: r for r in event_results
            if r.competitor_type == locked_event.event_type
        }
        missing_ids = set(missing_current_ids)
        if all_heats_complete:
            for event_heat in event_heats:
                missing_ids.update(_pkg._missing_heat_results(event_heat, locked_event, event_result_map))
        missing_comps = _pkg.competitor_lookup_for_event(locked_event, sorted(missing_ids)) if missing_ids else {}
        missing_names = [
            str(getattr(missing_comps.get(cid), 'display_name', f'competitor {cid}'))
            for cid in sorted(missing_ids)
        ]
        if missing_ids:
            locked_event.is_finalized = False
            locked_event.status = 'in_progress'
        finalize_deferred = bool(all_heats_complete and partial_rows)
        finalize_failed = False
        if all_heats_complete and not partial_rows and not missing_ids:
            try:
                with _pkg.db.session.begin_nested():
                    _pkg.engine.calculate_positions(locked_event)
                    _pkg._capture_shadow_outcomes(locked_event, judge_user_id)
            except Exception as exc:
                logger.error('auto-finalize failed for event %s: %s', locked_event.id, exc)
                locked_event.is_finalized = False
                locked_event.status = 'in_progress'
                finalize_failed = True

        _pkg._add_scoring_audit(
            'heat_results_saved',
            'heat',
            locked_heat.id,
            judge_user_id=judge_user_id,
            details={
                'event_id': locked_event.id,
                'result_updates': changes,
                'judge_user_id': judge_user_id,
            },
        )

        undo_token = {
            'heat_id': locked_heat.id,
            'event_id': locked_event.id,
            'heat_version': locked_heat.version_id,
            'result_versions': {
                str(result.id): result.version_id
                for result in EventResult.query.filter(
                    EventResult.event_id == locked_event.id,
                    EventResult.competitor_id.in_(competitor_ids),
                    EventResult.competitor_type == locked_event.event_type,
                ).all()
            },
            'saved_at': datetime.now(timezone.utc).isoformat(),
        }

        outcome = _build_submission_outcome(
            event=locked_event,
            heat=locked_heat,
            undo_token=undo_token,
            finalize_failed=finalize_failed,
            missing_names=missing_names,
            finalize_deferred=finalize_deferred,
            partial_names=partial_names,
            invalid=invalid,
        )

        receipt = None
        if request_id:
            assert judge_user_id is not None
            receipt = _pkg._create_submission_receipt(
                request_id=request_id,
                tournament_id=tournament_id,
                heat_id=locked_heat.id,
                judge_user_id=judge_user_id,
                payload_sha256=payload_sha256,
                outcome=outcome,
            )
        _pkg.db.session.commit()

    except StaleDataError:
        _pkg.db.session.rollback()
        return {
            'ok': False,
            'category': 'warning',
            'message': 'These scores were updated by another judge while you were entering results. '
                       'Please reload to see the latest values before saving again.',
            'redirect_kind': 'heat_entry',
            'redirect_event_id': locked_event.id,
            'redirect_heat_id': locked_heat.id,
            'status_code': 409,
        }
    except IntegrityError:
        _pkg.db.session.rollback()
        if request_id:
            raced_receipt = _pkg.db.session.get(ScoreSubmissionReceipt, request_id)
            if raced_receipt is not None:
                return _pkg._outcome_from_receipt(
                    raced_receipt,
                    tournament_id=tournament_id,
                    heat_id=original_heat_id,
                    event_id=original_event_id,
                    judge_user_id=judge_user_id,
                    payload_sha256=payload_sha256,
                )
        return {
            'ok': False,
            'category': 'error',
            'message': 'A database constraint was violated while saving results. '
                       'Check for duplicate entries and try again.',
            'redirect_kind': 'heat_entry',
            'redirect_event_id': locked_event.id,
            'redirect_heat_id': locked_heat.id,
            'status_code': 409,
        }

    _pkg.invalidate_tournament_caches(tournament_id)
    if receipt is not None:
        outcome['receipt'] = _receipt_public(receipt)
        outcome['receipt_replayed'] = False
    return outcome
