"""Spacing constants, physical stand conflicts, and sequence/closer invariants."""

from __future__ import annotations

from typing import Any, Iterator

from models import Event, Flight, Heat, Tournament

# Global fallback spacing for stand types without a specific tier.
MIN_HEAT_SPACING = 4
TARGET_HEAT_SPACING = 5

PARTNERED_AXE_EVENT_NAME = 'Partnered Axe Throw'
PARTNERED_AXE_SHOW_TEAM_COUNT = 4

# Placement modes for non-Chokerman spillover events.
PLACEMENT_MODE_ROUNDROBIN = 'roundrobin'
PLACEMENT_MODE_CLUSTER = 'cluster'
VALID_PLACEMENT_MODES = {PLACEMENT_MODE_ROUNDROBIN, PLACEMENT_MODE_CLUSTER}
DEFAULT_HEATS_PER_FLIGHT = 8

# Ordinary passes before retrying unresolved field, recovery and dummy conflicts.
N_OPTIMIZATION_PASSES = 5

# Per-stand-type spacing tiers: (min_spacing, target_spacing).
EVENT_SPACING_TIERS: dict[str, tuple[int, int]] = {
    'springboard':    (6, 8),
    'saw_hand':       (5, 7),
    'underhand':      (4, 5),
    'standing_block': (4, 5),
    'cookie_stack':   (4, 5),
    'obstacle_pole':  (4, 5),
    'hot_saw':        (4, 5),
    'speed_climb':    (4, 5),
    'stock_saw':      (4, 5),
}

_CONFLICTING_STANDS: dict[str, set[str]] = {
    'standing_block': {'cookie_stack'},
    'cookie_stack': {'standing_block'},
    'stock_saw': {'saw_hand', 'hot_saw'},
    'saw_hand': {'stock_saw', 'hot_saw'},
    'hot_saw': {'stock_saw', 'saw_hand'},
    'obstacle_pole': {'speed_climb'},
    'speed_climb': {'obstacle_pole'},
}
# Minimum gap between conflicting stand types (approximately one flight block)
_STAND_CONFLICT_GAP = 8

_SAME_STAND_TYPE_MIN_GAP = 2
_SAME_STAND_TYPE_PENALTY = 200.0

EVENT_FLIGHT_CAP_PENALTY = 2000.0
EVENT_FLIGHT_CAP_SCORE_PENALTY = 500.0


class FlightRebuildSafetyError(RuntimeError):
    """Raised when a schedule mutation would violate a race-day invariant."""

    def __init__(self, message: str, *, reason: str = 'schedule_safety'):
        super().__init__(message)
        self.reason = reason


def _is_chokerman_run2_heat(heat: Heat) -> bool:
    """Return whether a heat is a flighted college Chokerman Run 2 closer."""
    return (
        heat.event is not None
        and heat.event.event_type == 'college'
        and heat.event.name == "Chokerman's Race"
        and heat.run_number == 2
    )


def validate_chokerman_closer_invariant(
    tournament: Tournament,
    *,
    flights: list[Flight] | None = None,
    projected_order: list[Heat] | None = None,
) -> dict[str, Any]:
    """Require every flighted Chokerman Run 2 heat to close the final flight.

    Routes may call this with only a tournament to validate persisted schedule
    state. Scheduling code can pass its locked flights and projected heat order
    so the exact same invariant validates an in-memory plan before it is flushed.
    """
    ordered_flights = list(flights) if flights is not None else (
        Flight.query
        .filter_by(tournament_id=tournament.id)
        .order_by(Flight.flight_number, Flight.id)
        .all()
    )
    ordered_flights.sort(key=lambda flight: (flight.flight_number, flight.id))

    if projected_order is None:
        flight_indexes = {
            flight.id: index for index, flight in enumerate(ordered_flights)
        }
        if flight_indexes:
            projected_order = (
                Heat.query
                .filter(Heat.flight_id.in_(list(flight_indexes)))
                .all()
            )
            projected_order.sort(
                key=lambda heat: (
                    flight_indexes[heat.flight_id],
                    heat.flight_position is None,
                    heat.flight_position if heat.flight_position is not None else 0,
                    heat.id,
                )
            )
        else:
            projected_order = []
    else:
        projected_order = list(projected_order)

    closers = [heat for heat in projected_order if _is_chokerman_run2_heat(heat)]
    if not closers:
        return {
            'valid': True,
            'last_flight_id': ordered_flights[-1].id if ordered_flights else None,
            'chokerman_run2_heat_ids': [],
        }

    last_flight_id = ordered_flights[-1].id if ordered_flights else None
    first_closer_index = next(
        index
        for index, heat in enumerate(projected_order)
        if _is_chokerman_run2_heat(heat)
    )
    closer_is_final_suffix = (
        last_flight_id is not None
        and all(heat.flight_id == last_flight_id for heat in closers)
        and all(
            _is_chokerman_run2_heat(heat)
            for heat in projected_order[first_closer_index:]
        )
    )
    if not closer_is_final_suffix:
        raise FlightRebuildSafetyError(
            "College Chokerman's Race Run 2 heats must form the final suffix "
            'of the last flight.',
            reason='chokerman_closer_suffix',
        )

    expected_closers = sorted(
        closers,
        key=lambda heat: (
            heat.event.gender or '',
            heat.event_id,
            heat.heat_number,
            heat.id,
        ),
    )
    if [heat.id for heat in closers] != [heat.id for heat in expected_closers]:
        raise FlightRebuildSafetyError(
            "College Chokerman's Race Run 2 heats must preserve heat-number "
            'order within the final suffix.',
            reason='chokerman_closer_order',
        )

    return {
        'valid': True,
        'last_flight_id': last_flight_id,
        'chokerman_run2_heat_ids': [heat.id for heat in closers],
    }


def _get_spacing(event: Event | None) -> tuple[int, int]:
    """Return (min_spacing, target_spacing) for this event's stand type."""
    st = getattr(event, 'stand_type', None) or ''
    return EVENT_SPACING_TIERS.get(st, (MIN_HEAT_SPACING, TARGET_HEAT_SPACING))


def _stand_blocked(stand_type: str | None, last: dict[str, int] | None, position: int) -> bool:
    if not last or not stand_type:
        return False
    return any(
        conflict in last and position - last[conflict] < _STAND_CONFLICT_GAP
        for conflict in _CONFLICTING_STANDS.get(stand_type, ())
    )


def _has_climb_slot(ordered: list[dict[str, Any]]) -> bool:
    """Is there an insertion point with enough clearance on both sides?"""
    clearance = _STAND_CONFLICT_GAP - 1
    poles = [
        i for i, hd in enumerate(ordered)
        if getattr(hd['event'], 'stand_type', None) == 'obstacle_pole'
    ]
    return (
        not poles or poles[0] >= clearance or len(ordered) - 1 - poles[-1] >= clearance
        or any(b - a - 1 >= 2 * clearance for a, b in zip(poles, poles[1:]))
    )


def _shared_fields(kinds: set[str | None]) -> set[frozenset[str]]:
    """Physical fields where every setup conflicts with every other setup."""
    return {
        frozenset({kind, *others} & kinds)
        for kind, others in _CONFLICTING_STANDS.items()
        if kind in kinds and others.intersection(kinds)
        and all(others - {other} <= _CONFLICTING_STANDS[other] for other in others)
    }


def _remaining_reset_shortfall(
    fields: set[frozenset[str]],
    counts: dict[str | None, int],
    last: dict[str, int],
    position: int,
    choice: str | None,
    remaining: int,
) -> int:
    """Lower bound on the extra slots needed if this heat runs next."""
    shortage = 0
    for field in fields:
        active = [kind for kind in field if counts[kind] > (kind == choice)]
        if not active:
            continue
        required = sum(counts[k] for k in field) - (choice in field)
        required += (len(active) - 1) * (_STAND_CONFLICT_GAP - 1)
        previous = max(
            (position if kind == choice else last.get(kind, -_STAND_CONFLICT_GAP))
            for kind in field if kind not in active
        ) if len(active) < len(field) else -_STAND_CONFLICT_GAP
        required += max(0, previous + _STAND_CONFLICT_GAP - (position + 1))
        shortage += max(0, required - remaining)
    return shortage


def competitor_intervals(ordered_heats: list[Heat]) -> Iterator[tuple[Any, int, int, int]]:
    """Yield successive Saturday starts using division-safe assignment IDs.

    Positions are zero-based here. Convert to show numbers only for display.
    """
    last: dict[Any, int] = {}
    for position, heat in enumerate(ordered_heats):
        minimum, _ = _get_spacing(heat.event)
        for assignment in heat.assignments:
            previous = last.get(assignment.uid)
            if previous is not None:
                yield assignment, previous, position, minimum
            last[assignment.uid] = position


def validate_competitor_spacing(tournament: Tournament) -> dict[str, Any]:
    """Summarize the same intervals used by the flight audit and Preflight."""
    import services.flight_builder as _pkg

    heats = (
        Heat.query.join(Flight, Heat.flight_id == Flight.id)
        .filter(Flight.tournament_id == tournament.id)
        .order_by(Flight.flight_number, Heat.flight_position, Heat.id)
        .all()
    )
    violations = [
        {
            'competitor_id': assignment.competitor_id,
            'competitor_type': assignment.competitor_type,
            'heat_1': first + 1,
            'heat_2': second + 1,
            'spacing': second - first,
            'required': minimum,
        }
        for assignment, first, second, minimum in _pkg.competitor_intervals(heats)
        if second - first < minimum
    ]
    return {
        'valid': not violations, 'total_heats': len(heats),
        'violations': violations, 'violation_count': len(violations),
    }


def find_stand_conflicts(ordered_heats: list[Heat]) -> list[dict[str, Any]]:
    """Return physical-stand conflicts in one proposed global heat order."""
    last_seen: dict[str, tuple[int, Heat]] = {}
    conflicts: list[dict[str, Any]] = []
    for position, heat in enumerate(ordered_heats):
        stand_type = getattr(heat.event, 'stand_type', None)
        if not stand_type:
            continue
        for conflict_type in _CONFLICTING_STANDS.get(stand_type, ()):
            previous = last_seen.get(conflict_type)
            if previous is None:
                continue
            previous_position, previous_heat = previous
            gap = position - previous_position
            if gap < _STAND_CONFLICT_GAP:
                conflicts.append({
                    'heat_ids': (previous_heat.id, heat.id),
                    'stand_types': (conflict_type, stand_type),
                    'gap': gap,
                })
        last_seen[stand_type] = (position, heat)
    return conflicts


def event_sequence_violations(ordered_heats: list[Heat]) -> list[dict[str, Any]]:
    """Check each event's run and heat numbers across all Saturday flights."""
    previous: dict[int, tuple[tuple[int, int], int]] = {}
    violations: list[dict[str, Any]] = []
    for position, heat in enumerate(ordered_heats):
        key = (heat.run_number, heat.heat_number)
        if heat.event_id in previous:
            last, last_position = previous[heat.event_id]
            if key < last:
                violations.append({
                    'event': heat.event.display_name if heat.event else str(heat.event_id),
                    'heat_number': heat.heat_number,
                    'run_number': heat.run_number,
                    'previous_heat_number': last[1],
                    'previous_run_number': last[0],
                    'global_position': position,
                    'previous_global_position': last_position,
                    'flight': heat.flight.flight_number if heat.flight else None,
                })
        previous[heat.event_id] = (key, position)
    return violations
