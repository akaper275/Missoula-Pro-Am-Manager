"""Event finalization workflow."""

from __future__ import annotations

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from models import Event


def finalize_event_results(
    *,
    event: Event,
    tournament_id: int,
    judge_user_id: int | None,
) -> dict:
    import services.scoring_workflow as _pkg

    warnings = _pkg.engine.validate_finalization(event)
    results_by_comp = {
        row.competitor_id: row for row in event.results.all()
        if row.competitor_type == event.event_type
    }
    if any(_pkg._missing_heat_results(heat, event, results_by_comp) for heat in event.heats.all()):
        return {
            'ok': False,
            'warnings': warnings,
            'message': 'Event results are incomplete. Score every heat entrant or record a non-finish before finalizing.',
            'status_code': 409,
        }

    try:
        with _pkg.db.session.begin_nested():
            _pkg.engine.calculate_positions(event)
            _pkg._capture_shadow_outcomes(event, judge_user_id)
            _pkg.log_action(
                'event_finalized',
                'event',
                event.id,
                {
                    'tournament_id': tournament_id,
                    'judge_user_id': judge_user_id,
                },
            )
        _pkg.db.session.commit()
    except StaleDataError:
        _pkg.db.session.rollback()
        return {
            'ok': False,
            'warnings': warnings,
            'message': 'Results were modified by another judge during finalization. Reload and finalize again.',
            'status_code': 409,
        }
    except IntegrityError:
        _pkg.db.session.rollback()
        return {
            'ok': False,
            'warnings': warnings,
            'message': 'A database constraint error occurred during finalization. Contact an admin if this persists.',
            'status_code': 409,
        }

    _pkg.invalidate_tournament_caches(tournament_id)
    return {
        'ok': True,
        'warnings': warnings,
        'message': f'{event.display_name} finalized.',
        'status_code': 200,
    }
