"""College spillover integration, Pro-Am Relay placement, and FlightBuilder facade."""

from __future__ import annotations

import logging
from typing import Any

from config import DAY_SPLIT_EVENT_NAMES
from models import Event, Flight, Heat, HeatAssignment, Tournament
from services.flight_builder.locking import serialize_sqlite_schedule_writer
from services.flight_builder.spacing import (
    _STAND_CONFLICT_GAP,
    DEFAULT_HEATS_PER_FLIGHT,
    PLACEMENT_MODE_CLUSTER,
    PLACEMENT_MODE_ROUNDROBIN,
    VALID_PLACEMENT_MODES,
    FlightRebuildSafetyError,
    _is_chokerman_run2_heat,
)

logger = logging.getLogger(__name__)


def _resolve_placement_mode(tournament: Tournament, placement_mode: str | None) -> str:
    if placement_mode is None:
        try:
            cfg = tournament.get_schedule_config() or {}
            placement_mode = cfg.get('saturday_college_placement_mode') or PLACEMENT_MODE_ROUNDROBIN
        except Exception:
            placement_mode = PLACEMENT_MODE_ROUNDROBIN
    if placement_mode not in VALID_PLACEMENT_MODES:
        logger.warning(
            'integrate_college_spillover_into_flights: unknown placement_mode %r, '
            'falling back to %r', placement_mode, PLACEMENT_MODE_ROUNDROBIN,
        )
        placement_mode = PLACEMENT_MODE_ROUNDROBIN
    return placement_mode


def _load_and_validate_flights(tournament: Tournament) -> tuple[list[Flight], dict[int, list[Heat]], list[Heat]]:
    flights = (
        Flight.query
        .filter_by(tournament_id=tournament.id)
        .order_by(Flight.id)
        .with_for_update()
        .all()
    )
    flights.sort(key=lambda flight: (flight.flight_number, flight.id))
    if not flights:
        return [], {}, []

    for previous_flight, flight in zip(flights, flights[1:]):
        if previous_flight.flight_number == flight.flight_number:
            raise ValueError(
                f'Tournament {tournament.id} has duplicate flight_number '
                f'{flight.flight_number} on flights {previous_flight.id} and '
                f'{flight.id}.'
            )

    flight_list_indexes = {flight.id: index for index, flight in enumerate(flights)}
    flight_heats: dict[int, list[Heat]] = {flight.id: [] for flight in flights}
    batched_flight_heats = (
        Heat.query
        .filter(Heat.flight_id.in_(list(flight_list_indexes)))
        .all()
    )
    batched_flight_heats.sort(
        key=lambda heat: (
            flight_list_indexes[heat.flight_id],
            heat.flight_position is None,
            heat.flight_position if heat.flight_position is not None else 0,
            heat.id,
        )
    )
    for heat in batched_flight_heats:
        flight_heats[heat.flight_id].append(heat)

    for flight in flights:
        seen_positions: dict[int, int] = {}
        for heat in flight_heats[flight.id]:
            position = heat.flight_position
            if position is None:
                raise ValueError(
                    f'Flight {flight.flight_number} heat {heat.id} has missing '
                    'flight_position.'
                )
            if position <= 0:
                raise ValueError(
                    f'Flight {flight.flight_number} heat {heat.id} has '
                    f'non-positive flight_position {position}.'
                )
            if position in seen_positions:
                raise ValueError(
                    f'Flight {flight.flight_number} has duplicate '
                    f'flight_position {position} for heats '
                    f'{seen_positions[position]} and {heat.id}.'
                )
            seen_positions[position] = heat.id

    return flights, flight_heats, batched_flight_heats


def _collect_spillover_event_heats(events: list[Event]) -> list[tuple[Event, list[Heat]]]:
    def _event_order_key(event: Event) -> tuple[int, str, str]:
        priority = {'Speed Climb': 0, "Chokerman's Race": 1}.get(event.name, 2)
        return (priority, event.name, event.gender or '')

    event_heat_groups: list[tuple[Event, list[Heat]]] = []
    for event in sorted(events, key=_event_order_key):
        if event.name in DAY_SPLIT_EVENT_NAMES:
            heats = list(event.heats.filter_by(run_number=2).order_by(Heat.heat_number).all())
            if not heats:
                raise FlightRebuildSafetyError(
                    f'Mandatory Saturday event {event.display_name} has no '
                    'Run 2 heats. Generate both runs before building flights.'
                )
        else:
            heats = list(event.heats.order_by(Heat.run_number, Heat.heat_number).all())
        if heats:
            event_heat_groups.append((event, heats))
    return event_heat_groups


@serialize_sqlite_schedule_writer
def integrate_college_spillover_into_flights(
    tournament: Tournament,
    college_event_ids: list[int] | None = None,
    commit: bool = False,
    placement_mode: str | None = None,
) -> dict[str, Any]:
    """
    Assign selected college spillover heats into existing Saturday pro flights.

    Day-split events (config.DAY_SPLIT_EVENT_NAMES — Chokerman's Race and Speed
    Climb) contribute Run 2 only, per Missoula rules. Chokerman's Race Run 2
    heats are always placed at the end of the last flight to serve as the show
    climax — no other heats are inserted after them.
    """
    import services.flight_builder as _pkg

    _pkg.lock_tournament_schedule(tournament)

    placement_mode = _resolve_placement_mode(tournament, placement_mode)

    requested_ids = {int(v) for v in (college_event_ids or [])}
    resolved_requested = (
        tournament.events.filter(Event.id.in_(requested_ids)).all()
        if requested_ids else []
    )
    ignored_non_college_event_ids = sorted(
        event.id for event in resolved_requested if event.event_type != 'college'
    )
    selected_events = [
        event for event in resolved_requested
        if event.event_type == 'college'
    ]

    mandatory_events = tournament.events.filter(
        Event.event_type == 'college',
        Event.name.in_(list(DAY_SPLIT_EVENT_NAMES)),
    ).all()
    events_by_id = {event.id: event for event in selected_events}
    events_by_id.update((event.id, event) for event in mandatory_events)
    events = list(events_by_id.values())

    def _result(message: str, **values: Any) -> dict[str, Any]:
        result: dict[str, Any] = {
            'integrated_heats': 0,
            'skipped_completed': 0,
            'events': 0,
            'ignored_non_college_event_ids': ignored_non_college_event_ids,
            'unavoidable_stand_conflicts': [],
            'message': message,
        }
        result.update(values)
        return result

    flights, flight_heats, batched_flight_heats = _load_and_validate_flights(tournament)
    if not flights:
        return _result('No flights available.')

    last_flight = flights[-1]
    integrated = 0
    skipped_completed = 0
    per_event = 0
    flight_idx = 0
    flight_list_indexes = {flight.id: index for index, flight in enumerate(flights)}

    if not events:
        message = 'No selected spillover events.'
        if ignored_non_college_event_ids:
            message += (
                f' Ignored {len(ignored_non_college_event_ids)} selected '
                'non-college event ID(s).'
            )
        return _result(message)

    def _candidate_insert_index(candidate_flight: Flight, candidate_heat: Heat) -> int:
        placed_heats = flight_heats[candidate_flight.id]
        insert_at = len(placed_heats)
        if _is_chokerman_run2_heat(candidate_heat):
            return insert_at
        for index, other in enumerate(placed_heats):
            if candidate_flight is last_flight and _is_chokerman_run2_heat(other):
                return index
            if other.event_id == candidate_heat.event_id and (
                other.run_number, other.heat_number
            ) > (candidate_heat.run_number, candidate_heat.heat_number):
                return index
        return insert_at

    def _projected_order(
        candidate_flight: Flight | None = None,
        candidate_heat: Heat | None = None,
        at: int | None = None,
    ) -> list[Heat]:
        ordered: list[Heat] = []
        for flight in flights:
            placed_heats = flight_heats[flight.id]
            if candidate_flight is flight and candidate_heat is not None:
                insert_at = _candidate_insert_index(flight, candidate_heat) if at is None else at
                ordered.extend(placed_heats[:insert_at])
                ordered.append(candidate_heat)
                ordered.extend(placed_heats[insert_at:])
            else:
                ordered.extend(placed_heats)
        return ordered

    _pkg.validate_chokerman_closer_invariant(
        tournament,
        flights=flights,
        projected_order=_projected_order(),
    )

    def _conflict_identity(conflict: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(conflict['heat_ids'])

    def _spacing_cost(order: list[Heat], added_ids: set[int]) -> tuple[int, int, int]:
        consecutive = count = shortfall = 0
        for _, first, second, minimum in _pkg.competitor_intervals(order):
            gap = second - first
            if gap < minimum and (order[first].id in added_ids or order[second].id in added_ids):
                consecutive += gap == 1
                count += 1
                shortfall += minimum - gap
        return consecutive, count, shortfall

    def _setup_cost(order: list[Heat], existing: set[tuple[Any, ...]]) -> tuple[int, int]:
        conflicts = [
            c for c in _pkg.find_stand_conflicts(order)
            if _conflict_identity(c) not in existing
        ]
        return len(conflicts), sum(_STAND_CONFLICT_GAP - int(c['gap']) for c in conflicts)

    event_heat_groups = _collect_spillover_event_heats(events)

    unplaced_heats = [
        heat
        for _event, heats in event_heat_groups
        for heat in heats
        if heat.status != 'completed' and heat.flight_id is None
    ]
    nonpending_flights = [flight for flight in flights if flight.status != 'pending']
    if unplaced_heats and nonpending_flights:
        blocked = ', '.join(
            f'{flight.flight_number} ({flight.status})'
            for flight in nonpending_flights
        )
        raise FlightRebuildSafetyError(
            'Cannot integrate new spillover because all candidate flights must '
            f'be pending; blocked flight(s): {blocked}.'
        )
    nonpending_flight_heats = [
        heat for heat in batched_flight_heats if heat.status != 'pending'
    ]
    if unplaced_heats and nonpending_flight_heats:
        statuses = ', '.join(
            f'{heat.id} ({heat.status})' for heat in nonpending_flight_heats
        )
        raise FlightRebuildSafetyError(
            'Cannot integrate new spillover because all flighted heats must be '
            f'pending; blocked heat(s): {statuses}.'
        )
    initial_order = _projected_order()
    initial_conflict_ids = {
        _conflict_identity(conflict) for conflict in _pkg.find_stand_conflicts(initial_order)
    }

    def _choose_flight(heat: Heat, cursor: int, direction: int) -> tuple[Flight, int]:
        if placement_mode == PLACEMENT_MODE_CLUSTER:
            preferred_flights = [
                flight for flight in flights
                if len(flight_heats[flight.id]) < DEFAULT_HEATS_PER_FLIGHT
            ]
            if not preferred_flights:
                minimum_size = min(len(flight_heats[flight.id]) for flight in flights)
                preferred_flights = [
                    flight for flight in flights
                    if len(flight_heats[flight.id]) == minimum_size
                ]
        else:
            preferred_flights = [
                flights[(cursor + direction * offset) % len(flights)]
                for offset in range(len(flights))
            ]

        current_conflict_ids = {
            _conflict_identity(conflict)
            for conflict in _pkg.find_stand_conflicts(_projected_order())
        }
        candidates: list[tuple[tuple[tuple[int, int, int], tuple[int, int], int], Flight]] = []
        fallback = [flight for flight in flights if flight not in preferred_flights]
        for preference, candidate_flight in enumerate(preferred_flights + fallback):
            projected_order = _projected_order(candidate_flight, heat)
            event_keys = [
                (row.run_number, row.heat_number) for row in projected_order
                if row.event_id == heat.event_id
            ]
            if event_keys != sorted(event_keys):
                continue
            rank = (
                _spacing_cost(projected_order, {heat.id}),
                _setup_cost(projected_order, current_conflict_ids),
                preference,
            )
            candidates.append((rank, candidate_flight))

        if not candidates:
            raise FlightRebuildSafetyError(
                f'Cannot place {heat.event.display_name} heat {heat.heat_number} in sequence. '
                'Rebuild pending flights before adding spillover.'
            )
        (rest, setup, _), target = min(candidates, key=lambda item: item[0])
        insert_at = _candidate_insert_index(target, heat)
        if rest[1] or setup[0]:
            for _, flight in sorted(candidates, key=lambda row: row[0]):
                end = _candidate_insert_index(flight, heat)
                for at in range(end - 1, -1, -1):
                    trial = _projected_order(flight, heat, at)
                    keys = [
                        (row.run_number, row.heat_number) for row in trial
                        if row.event_id == heat.event_id
                    ]
                    if keys != sorted(keys):
                        break
                    if any(_conflict_identity(c) not in current_conflict_ids
                           for c in _pkg.find_stand_conflicts(trial)):
                        continue
                    spacing = _spacing_cost(trial, {heat.id})
                    if spacing < rest or (setup[0] and spacing == rest):
                        if not spacing[1]:
                            return flight, at
                        rest, setup = spacing, (0, 0)
                        target, insert_at = flight, at
        return target, insert_at

    def _plan_event(pending: list[Heat], direction: int) -> tuple[list[tuple[Heat, Flight, int]], tuple[int, int, int], tuple[int, int]]:
        cursor = flight_idx if direction == 1 else len(flights) - 1
        plan: list[tuple[Heat, Flight, int]] = []
        for heat in pending[::direction]:
            target, at = _choose_flight(heat, cursor, direction)
            flight_heats[target.id].insert(at, heat)
            plan.append((heat, target, at))
            cursor = (flight_list_indexes[target.id] + direction) % len(flights)

        order = _projected_order()
        rest = _spacing_cost(order, {h.id for h in pending})
        setup = _setup_cost(order, initial_conflict_ids)
        for _, target, at in reversed(plan):
            flight_heats[target.id].pop(at)
        return plan, rest, setup

    def _append_to_flight(heat: Heat, target: Flight, insert_at: int | None = None) -> None:
        placed_heats = flight_heats[target.id]
        if insert_at is None:
            insert_at = _candidate_insert_index(target, heat)
        if insert_at < len(placed_heats):
            tail = placed_heats[insert_at:]
            tail_positions = [tail_heat.flight_position for tail_heat in tail]

            for tail_heat in tail:
                tail_heat.flight_position = None
            _pkg.db.session.flush()

            heat.flight_id = target.id
            heat.flight_position = tail_positions[0]
            for tail_heat, old_position in zip(tail, tail_positions):
                assert old_position is not None
                tail_heat.flight_position = old_position + 1
            placed_heats.insert(insert_at, heat)
        else:
            positions = [placed.flight_position for placed in placed_heats if placed.flight_position is not None]
            heat.flight_id = target.id
            heat.flight_position = max(positions, default=0) + 1
            placed_heats.append(heat)

    for event, heats in event_heat_groups:
        per_event += 1
        skipped_completed += sum(h.status == 'completed' for h in heats)
        pending = [h for h in heats if h.status != 'completed' and h.flight_id is None]
        if not pending:
            continue
        if event.name == "Chokerman's Race":
            for heat in pending:
                _append_to_flight(heat, last_flight)
        else:
            plan, rest, setup = _plan_event(pending, 1)
            if len(pending) > 1 and (setup[0] or rest[1]):
                alternate, other_rest, other_setup = _plan_event(pending, -1)
                if (other_rest <= rest and other_setup <= setup
                        and (other_setup < setup or other_rest < rest)):
                    plan = alternate
            for heat, target, at in plan:
                _append_to_flight(heat, target, at)
            if placement_mode == PLACEMENT_MODE_ROUNDROBIN:
                flight_idx = (flight_list_indexes[pending[-1].flight_id] + 1) % len(flights)
        integrated += len(pending)

    _pkg.validate_chokerman_closer_invariant(
        tournament,
        flights=flights,
        projected_order=_projected_order(),
    )
    _pkg.db.session.flush()
    unavoidable_stand_conflicts = [
        conflict for conflict in _pkg.find_stand_conflicts(_projected_order())
        if _conflict_identity(conflict) not in initial_conflict_ids
    ]
    if commit:
        _pkg.db.session.commit()
    message = 'College spillover heats integrated into flights.'
    if skipped_completed:
        message += f' {skipped_completed} completed heat(s) left unchanged.'
    if ignored_non_college_event_ids:
        message += (
            f' Ignored {len(ignored_non_college_event_ids)} selected '
            'non-college event ID(s).'
        )
    if unavoidable_stand_conflicts:
        message += (
            f' {len(unavoidable_stand_conflicts)} unavoidable stand conflict(s) '
            'introduced.'
        )
    return _result(
        message,
        integrated_heats=integrated,
        skipped_completed=skipped_completed,
        events=per_event,
        unavoidable_stand_conflicts=unavoidable_stand_conflicts,
    )


@serialize_sqlite_schedule_writer
def integrate_proam_relay_into_final_flight(tournament: Tournament, commit: bool = True) -> dict[str, Any]:
    """Place a single pseudo-Heat representing Pro-Am Relay in the final flight."""
    import services.flight_builder as _pkg
    from services.proam_relay import ProAmRelay

    relay_event = Event.query.filter_by(
        tournament_id=tournament.id, name='Pro-Am Relay',
    ).first()
    if not relay_event:
        return {'placed': False, 'reason': 'no_relay_event', 'team_count': 0}

    relay = ProAmRelay(tournament)
    state = relay.relay_data or {}
    teams = state.get('teams') or []
    status = state.get('status')
    if status not in ('drawn', 'in_progress', 'completed') or not teams:
        return {'placed': False, 'reason': 'not_drawn', 'team_count': 0}

    _pkg.lock_tournament_schedule(tournament)
    flights = (
        Flight.query
        .filter_by(tournament_id=tournament.id)
        .order_by(Flight.id)
        .with_for_update()
        .all()
    )
    flights.sort(key=lambda flight: (flight.flight_number, flight.id))
    existing_heats = (
        Heat.query.filter_by(event_id=relay_event.id).order_by(Heat.id).all()
    )
    completed_heat = next((heat for heat in existing_heats if heat.status == 'completed'), None)
    if completed_heat is not None:
        return {
            'placed': True,
            'heat_id': completed_heat.id,
            'flight_id': completed_heat.flight_id,
            'team_count': len(teams),
            'preserved_history': True,
        }

    if not flights:
        return {'placed': False, 'reason': 'no_flights', 'team_count': len(teams)}

    flight_indexes = {
        flight.id: index for index, flight in enumerate(flights)
    }
    flighted_heats = Heat.query.filter(
        Heat.flight_id.in_(list(flight_indexes))
    ).all()
    flighted_heats.sort(
        key=lambda heat: (
            flight_indexes[heat.flight_id],
            heat.flight_position is None,
            heat.flight_position if heat.flight_position is not None else 0,
            heat.id,
        )
    )

    nonpending_flights = [flight for flight in flights if flight.status != 'pending']
    if nonpending_flights:
        blocked = ', '.join(
            f'{flight.flight_number} ({flight.status})'
            for flight in nonpending_flights
        )
        raise FlightRebuildSafetyError(
            'Cannot integrate Pro-Am Relay because all flights must be pending; '
            f'blocked flight(s): {blocked}.'
        )

    nonpending_heats = [heat for heat in flighted_heats if heat.status != 'pending']
    if nonpending_heats:
        blocked = ', '.join(
            f'{heat.id} ({heat.status})' for heat in nonpending_heats
        )
        raise FlightRebuildSafetyError(
            'Cannot integrate Pro-Am Relay because all flighted heats must be '
            f'pending; blocked heat(s): {blocked}.'
        )

    projected_without_relay = [
        heat for heat in flighted_heats if heat.event_id != relay_event.id
    ]
    _pkg.validate_chokerman_closer_invariant(
        tournament,
        flights=flights,
        projected_order=projected_without_relay,
    )

    existing_heat_ids = [heat.id for heat in existing_heats]
    if existing_heat_ids:
        HeatAssignment.query.filter(
            HeatAssignment.heat_id.in_(existing_heat_ids),
        ).delete(synchronize_session='fetch')
        Heat.query.filter(Heat.id.in_(existing_heat_ids)).delete(
            synchronize_session='fetch',
        )
        _pkg.db.session.flush()

    last_flight = flights[-1]
    final_flight_heats = [
        heat for heat in projected_without_relay
        if heat.flight_id == last_flight.id
    ]
    insert_index = next(
        (
            index for index, existing_heat in enumerate(final_flight_heats)
            if _is_chokerman_run2_heat(existing_heat)
        ),
        len(final_flight_heats),
    )

    for placed_heat in final_flight_heats:
        placed_heat.flight_position = None
    _pkg.db.session.flush()

    heat = Heat(
        event_id=relay_event.id,
        heat_number=1,
        run_number=1,
        flight_id=last_flight.id,
        status='pending',
    )
    heat.set_roster(relay_event.event_type, [], {})
    _pkg.db.session.add(heat)

    resequenced_final_flight = list(final_flight_heats)
    resequenced_final_flight.insert(insert_index, heat)
    for position, placed_heat in enumerate(resequenced_final_flight, start=1):
        placed_heat.flight_position = position

    projected_order = [
        placed_heat for placed_heat in projected_without_relay
        if placed_heat.flight_id != last_flight.id
    ]
    projected_order.extend(resequenced_final_flight)
    _pkg.validate_chokerman_closer_invariant(
        tournament,
        flights=flights,
        projected_order=projected_order,
    )

    if commit:
        _pkg.db.session.commit()
    else:
        _pkg.db.session.flush()

    return {
        'placed': True,
        'heat_id': heat.id,
        'flight_id': last_flight.id,
        'team_count': len(teams),
    }


class FlightBuilder:
    """Object-oriented facade for flight building operations."""

    def __init__(self, tournament: Tournament):
        self.tournament = tournament

    def build(self, num_flights: int | None = None) -> int:
        """Build pro flights. Returns number of flights created."""
        import services.flight_builder as _pkg

        logger.info('FlightBuilder.build tournament_id=%s num_flights=%s',
                    self.tournament.id, num_flights)
        return _pkg.build_pro_flights(self.tournament, num_flights=num_flights)

    def integrate_spillover(self, saturday_college_event_ids: list[int]) -> dict[str, Any]:
        """Integrate college spillover heats into existing Saturday flights."""
        import services.flight_builder as _pkg

        logger.info('FlightBuilder.integrate_spillover tournament_id=%s events=%s',
                    self.tournament.id, saturday_college_event_ids)
        return _pkg.integrate_college_spillover_into_flights(
            self.tournament, saturday_college_event_ids
        )

    def spacing(self, event: Event | None) -> tuple[int, int]:
        """Return (min_spacing, target_spacing) for the given event's stand type."""
        import services.flight_builder as _pkg

        return _pkg._get_spacing(event)
