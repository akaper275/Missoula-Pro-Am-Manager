"""Pro flight construction, multi-pass heat ordering, and partnered axe placement."""

from __future__ import annotations

import json
import logging
import math
from collections import Counter, defaultdict
from typing import Any, NamedTuple

from models import Event, Flight, Heat, HeatAssignment, Tournament
from services.flight_builder.locking import serialize_sqlite_schedule_writer
from services.flight_builder.spacing import (
    _SAME_STAND_TYPE_MIN_GAP,
    _SAME_STAND_TYPE_PENALTY,
    _STAND_CONFLICT_GAP,
    DEFAULT_HEATS_PER_FLIGHT,
    EVENT_FLIGHT_CAP_PENALTY,
    EVENT_FLIGHT_CAP_SCORE_PENALTY,
    N_OPTIMIZATION_PASSES,
    PARTNERED_AXE_EVENT_NAME,
    PARTNERED_AXE_SHOW_TEAM_COUNT,
    FlightRebuildSafetyError,
    _has_climb_slot,
    _remaining_reset_shortfall,
    _shared_fields,
    _stand_blocked,
)

logger = logging.getLogger(__name__)

# Phase 5: track LH flight-contention warnings from the most recent
# build_pro_flights() call so the route handler can surface them to the
# operator via flash. Keyed by tournament.id -> list of warning dicts.
_last_lh_flight_warnings: dict[int, list[dict[str, int]]] = {}


def get_last_lh_flight_warnings(tournament_id: int) -> list[dict[str, int]]:
    """Return LH-flight-contention warnings from the most recent build for
    the given tournament (empty list when there were none).
    """
    return list(_last_lh_flight_warnings.get(int(tournament_id), []))


class _FlightSlot(NamedTuple):
    block: int
    opener: bool
    closer: bool


def _flight_sizes(total: int, requested: int | None) -> list[int]:
    """Balance a selected count, keeping the default eight-heat slices."""
    if not total:
        return []
    if not requested or requested < 1:
        full, extra = divmod(total, DEFAULT_HEATS_PER_FLIGHT)
        return [DEFAULT_HEATS_PER_FLIGHT] * full + ([extra] if extra else [])
    count = min(int(requested), (total + 1) // 2)
    size, larger = divmod(total, count)
    return [size + (i < larger) for i in range(count)]


@serialize_sqlite_schedule_writer
def build_pro_flights(tournament: Tournament, num_flights: int | None = None, commit: bool = True) -> int:
    """
    Build flights for pro competition with event variety and competitor spacing.

    Args:
        tournament: Tournament to build flights for
        num_flights: Total number of flights to create. When provided, heats are
                     distributed evenly across that many flights. When omitted,
                     defaults to distributing in blocks of 8 heats per flight.
        commit: When True (default), commit the transaction at the end. When False,
                flush only so the caller can chain additional work inside a single
                outer transaction.

    Returns:
        Number of flights created
    """
    import services.flight_builder as _pkg

    _pkg.lock_tournament_schedule(tournament)

    existing_flights = (
        Flight.query
        .filter_by(tournament_id=tournament.id)
        .order_by(Flight.id)
        .with_for_update()
        .all()
    )
    active_flights = [flight for flight in existing_flights if flight.status != 'pending']
    if active_flights:
        blocked = ', '.join(
            f'{flight.flight_number} ({flight.status})'
            for flight in active_flights
        )
        raise FlightRebuildSafetyError(
            'Cannot rebuild flights after a flight starts; blocked flight(s): '
            f'{blocked}.'
        )

    existing_flight_ids = [flight.id for flight in existing_flights]
    if existing_flight_ids:
        completed_heat_count = Heat.query.filter(
            Heat.flight_id.in_(existing_flight_ids),
            Heat.status == 'completed',
        ).count()
        if completed_heat_count:
            raise FlightRebuildSafetyError(
                'Flights cannot be rebuilt after scoring begins because completed '
                'heat placements are historical records.'
            )
        active_heat_count = Heat.query.filter(
            Heat.flight_id.in_(existing_flight_ids),
            Heat.status == 'in_progress',
        ).count()
        if active_heat_count:
            raise FlightRebuildSafetyError(
                'Cannot rebuild flights while a heat is in progress because '
                'its published placement is active race-day state.'
            )

    if existing_flight_ids:
        Heat.query.filter(Heat.flight_id.in_(existing_flight_ids)).update(
            {'flight_id': None, 'flight_position': None}, synchronize_session=False
        )
    Flight.query.filter_by(tournament_id=tournament.id).delete(synchronize_session='fetch')

    pro_events = tournament.events.filter_by(event_type='pro').all()
    partnered_axe_event = next(
        (event for event in pro_events if event.name == PARTNERED_AXE_EVENT_NAME),
        None
    )
    partnered_axe_heats = _pkg._prepare_partnered_axe_show_heats(partnered_axe_event)

    fnf_event_ids: set[int] = set()
    try:
        schedule_config = tournament.get_schedule_config() or {}
        fnf_event_ids = {
            int(eid) for eid in schedule_config.get('friday_pro_event_ids', [])
            if str(eid).strip()
        }
    except Exception:
        logger.warning('flight_builder: could not read friday_pro_event_ids', exc_info=True)

    non_axe_events = [
        e for e in pro_events
        if not (partnered_axe_event and e.id == partnered_axe_event.id)
        and e.id not in fnf_event_ids
    ]
    non_axe_event_ids = [e.id for e in non_axe_events]
    event_by_id = {e.id: e for e in non_axe_events}

    batched_heats = (
        Heat.query
        .filter(
            Heat.event_id.in_(non_axe_event_ids),
            Heat.run_number == 1,
            Heat.status != 'completed',
        )
        .order_by(Heat.event_id, Heat.heat_number)
        .all()
    ) if non_axe_event_ids else []
    logger.debug('flight_builder: loaded %d non-axe heats for %d events',
                 len(batched_heats), len(non_axe_event_ids))

    lh_comp_ids: set[int] = set()
    for heat in batched_heats:
        event = event_by_id.get(heat.event_id)
        if event and getattr(event, 'stand_type', None) == 'springboard':
            lh_comp_ids.update(heat.get_competitors())

    lh_flags: dict[int, bool] = {}
    if lh_comp_ids:
        from models.competitor import ProCompetitor
        lh_rows = (
            ProCompetitor.query
            .filter(
                ProCompetitor.id.in_(lh_comp_ids),
                ProCompetitor.is_left_handed_springboard.is_(True),
            )
            .with_entities(ProCompetitor.id)
            .all()
        )
        lh_flags = {row.id: True for row in lh_rows}

    all_heats: list[dict[str, Any]] = []
    for heat in batched_heats:
        event = event_by_id.get(heat.event_id)
        if event:
            comps = set(heat.get_competitors())
            is_springboard = getattr(event, 'stand_type', None) == 'springboard'
            contains_lh = is_springboard and any(lh_flags.get(cid, False) for cid in comps)
            all_heats.append({
                'heat': heat,
                'event': event,
                'competitors': comps,
                'contains_lh': contains_lh,
            })

    if not all_heats and not partnered_axe_heats:
        return 0

    total_non_axe = len(all_heats)
    flight_sizes = _flight_sizes(total_non_axe, num_flights)
    if not flight_sizes and partnered_axe_heats:
        flight_sizes = [0]
    heats_per_flight = max(flight_sizes, default=DEFAULT_HEATS_PER_FLIGHT)

    gear_conflict_pairs: dict[int, set[int]] = {}
    try:
        from services.gear_sharing import build_gear_conflict_pairs
        gear_conflict_pairs = build_gear_conflict_pairs(tournament)
    except Exception:
        logger.warning('flight_builder: could not load gear conflict pairs', exc_info=True)

    ordered_heats = _pkg._optimize_heat_order(
        all_heats, heats_per_flight, N_OPTIMIZATION_PASSES,
        gear_conflict_pairs=gear_conflict_pairs, flight_sizes=flight_sizes,
    )
    if not _has_climb_slot(ordered_heats) and Heat.query.join(Event).filter(
        Event.tournament_id == tournament.id, Event.event_type == 'college',
        Event.name == 'Speed Climb', Heat.run_number == 2, Heat.status == 'pending',
    ).first() is not None:
        alternative = _pkg._optimize_heat_order(
            all_heats, heats_per_flight, N_OPTIMIZATION_PASSES,
            gear_conflict_pairs=gear_conflict_pairs, flight_sizes=flight_sizes,
            reserve_climb=True,
        )
        if _has_climb_slot(alternative) and not _pkg.find_stand_conflicts([hd['heat'] for hd in alternative]):
            ordered_heats = alternative
    total_heats = len(ordered_heats)

    flights_created = 0
    heat_index = 0
    created_flights: list[Flight] = []
    lh_count_per_flight: dict[int, int] = {}

    for flight_num, flight_size in enumerate(flight_sizes, start=1):
        flight = Flight(
            tournament_id=tournament.id,
            flight_number=flight_num
        )
        _pkg.db.session.add(flight)
        _pkg.db.session.flush()
        created_flights.append(flight)

        heats_in_flight = 0
        while heats_in_flight < flight_size and heat_index < total_heats:
            heat_data = ordered_heats[heat_index]
            heat_data['heat'].flight_id = flight.id
            heat_data['heat'].flight_position = heats_in_flight + 1
            if heat_data.get('contains_lh'):
                lh_count_per_flight[flight_num] = lh_count_per_flight.get(flight_num, 0) + 1
            heat_index += 1
            heats_in_flight += 1

        flights_created += 1

    lh_warnings_for_tournament: list[dict[str, int]] = []
    for fnum, count in lh_count_per_flight.items():
        if count > 1:
            logger.warning(
                'LH DUMMY CONTENTION: flight %d has %d LH-containing heats. '
                'Only one physical LH springboard dummy exists. '
                'Manual review recommended.',
                fnum, count,
            )
            lh_warnings_for_tournament.append({
                'flight_number': fnum,
                'lh_count': count,
            })
    if lh_warnings_for_tournament:
        _last_lh_flight_warnings[tournament.id] = lh_warnings_for_tournament
    else:
        _last_lh_flight_warnings.pop(tournament.id, None)

    _pkg._insert_partnered_axe_heats(created_flights, partnered_axe_heats)

    if commit:
        _pkg.db.session.commit()
    else:
        _pkg.db.session.flush()
    return flights_created


def _prepare_partnered_axe_show_heats(event: Event | None) -> list[Heat]:
    """
    Return partnered axe heats to place into the show.

    If prelim standings are available, rebuild partnered axe to the top
    PARTNERED_AXE_SHOW_TEAM_COUNT pairs.
    """
    import services.flight_builder as _pkg

    if not event:
        return []

    qualifier_pairs = _get_partnered_axe_qualifier_pairs(event, PARTNERED_AXE_SHOW_TEAM_COUNT)
    if not qualifier_pairs:
        return list(event.heats.filter_by(run_number=1).order_by(Heat.heat_number).all())

    state = _partnered_axe_state(event)
    finalists = state.get('finalists') if isinstance(state, dict) else []
    if not isinstance(finalists, list):
        finalists = []
    if (
        (isinstance(state, dict) and state.get('stage') == 'completed')
        or any(pair.get('final_score') is not None for pair in finalists if isinstance(pair, dict))
    ):
        return list(event.heats.filter_by(run_number=1).order_by(Heat.heat_number).all())

    heat_ids = [h.id for h in Heat.query.filter_by(event_id=event.id).with_entities(Heat.id).all()]
    if heat_ids:
        HeatAssignment.query.filter(HeatAssignment.heat_id.in_(heat_ids)).delete(synchronize_session=False)
    Heat.query.filter_by(event_id=event.id).delete(synchronize_session=False)

    created = []
    for idx, pair in enumerate(qualifier_pairs, start=1):
        comp1 = pair.get('competitor1', {}) or {}
        comp2 = pair.get('competitor2', {}) or {}
        comp_ids = []
        if isinstance(comp1.get('id'), int):
            comp_ids.append(comp1['id'])
        if isinstance(comp2.get('id'), int):
            comp_ids.append(comp2['id'])

        heat = Heat(
            event_id=event.id,
            heat_number=idx,
            run_number=1
        )
        heat.set_roster('pro', comp_ids, {cid: 1 for cid in comp_ids})
        _pkg.db.session.add(heat)
        created.append(heat)

    _pkg.db.session.flush()
    return created


def _partnered_axe_state(event: Event) -> dict[str, Any]:
    """Return the dedicated Partnered Axe state document, or an empty dict."""
    raw_state = getattr(event, 'event_state', None) or event.payouts
    try:
        state = json.loads(raw_state or '{}')
    except (json.JSONDecodeError, TypeError):
        return {}
    return state if isinstance(state, dict) else {}


def _get_partnered_axe_qualifier_pairs(event: Event, count: int) -> list[dict[str, Any]]:
    """Read prelim standings from partnered axe event state and return top N pairs."""
    state = _partnered_axe_state(event)

    prelim_results = state.get('prelim_results')
    if not isinstance(prelim_results, list):
        prelim_results = []

    if not prelim_results:
        pairs = state.get('pairs', [])
        if isinstance(pairs, list):
            prelim_results = [p for p in pairs if p.get('prelim_score') is not None]
            prelim_results.sort(key=lambda x: x.get('prelim_score', 0), reverse=True)

    valid_pairs = []
    for pair in prelim_results:
        comp1 = pair.get('competitor1', {}) or {}
        comp2 = pair.get('competitor2', {}) or {}
        if not isinstance(comp1.get('id'), int) or not isinstance(comp2.get('id'), int):
            continue
        valid_pairs.append(pair)

    return valid_pairs[:count]


def _insert_partnered_axe_heats(flights: list[Flight], axe_heats: list[Heat]) -> None:
    """Assign partnered axe heats across flights in deterministic order."""
    if not flights or not axe_heats:
        return

    sorted_flights = sorted(flights, key=lambda f: f.flight_number)
    sorted_heats = sorted(axe_heats, key=lambda h: h.heat_number)

    per_flight, extra = divmod(len(sorted_heats), len(sorted_flights))
    remaining = iter(sorted_heats)
    for index, flight in enumerate(sorted_flights):
        for _ in range(per_flight + (index < extra)):
            heat = next(remaining)
            heat.flight_id = flight.id
            heat.flight_position = _next_flight_position(flight.id)


def _next_flight_position(flight_id: int) -> int:
    """Return next 1-based display position within a flight."""
    import services.flight_builder as _pkg

    max_pos = _pkg.db.session.query(_pkg.db.func.max(Heat.flight_position)).filter(
        Heat.flight_id == flight_id
    ).scalar()
    return int(max_pos or 0) + 1


def _optimize_heat_order(
    all_heats: list[dict[str, Any]],
    heats_per_flight: int = 8,
    n_passes: int = N_OPTIMIZATION_PASSES,
    gear_conflict_pairs: dict[int, set[int]] | None = None,
    flight_sizes: list[int] | None = None,
    reserve_climb: bool = False,
) -> list[dict[str, Any]]:
    """Optimize heat order using a multi-pass greedy algorithm."""
    import services.flight_builder as _pkg

    if not all_heats:
        return []

    event_queues: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for heat_data in all_heats:
        event_queues[heat_data['heat'].event_id].append(heat_data)
    for eid in event_queues:
        event_queues[eid].sort(
            key=lambda h: (h['heat'].run_number, h['heat'].heat_number)
        )
    event_ids = list(event_queues.keys())

    total_heats = len(all_heats)
    size = max(1, heats_per_flight)
    if flight_sizes is None:
        flight_sizes = [min(size, total_heats - start) for start in range(0, total_heats, size)]
    slots = [
        _FlightSlot(block, offset == 0, offset == count - 1)
        for block, count in enumerate(flight_sizes) for offset in range(count)
    ]
    target_flights = max(1, len(flight_sizes))
    event_per_flight_cap: dict[int, int] = {
        eid: max(1, math.ceil(len(queue) / target_flights))
        for eid, queue in event_queues.items()
    }

    directions = [(event_queues, slots)]
    ordinary = min(max(1, n_passes), len(event_ids))
    passes = [(i, False) for i in range(ordinary)]
    if n_passes >= N_OPTIMIZATION_PASSES and len(event_ids) > 1:
        directions.append(({eid: queue[::-1] for eid, queue in event_queues.items()}, slots[::-1]))
        passes.extend((i, True) for i in range(ordinary))
        passes.extend((i, False) for i in range(ordinary, 2 * _STAND_CONFLICT_GAP))

    starts = Counter(cid for hd in all_heats for cid in hd['competitors'])
    compare_rest = len(directions) > 1 and any(count > 1 for count in starts.values())
    best_ordered: list[dict[str, Any]] = []
    best_quality: tuple[Any, ...] | None = None
    left_heats = sum(bool(item.get('contains_lh')) for item in all_heats)
    plans = [
        (backward, queues, layout, favor_rest)
        for backward, (queues, layout) in enumerate(directions)
        for favor_rest in ((False, True) if compare_rest else (False,))
    ]
    for attempt, (turn, favor_recovery) in enumerate(passes):
        for backward, queues, layout, favor_rest in plans:
            offset = (turn * len(directions) + backward) % len(event_ids)
            rotated = event_ids[offset:] + event_ids[:offset]
            candidate = _single_pass_optimize(
                queues, rotated, heats_per_flight,
                gear_conflict_pairs=gear_conflict_pairs,
                event_per_flight_cap=event_per_flight_cap, slots=layout,
                reset_buffer=turn, reserve_climb=reserve_climb,
                pace_fields=turn % 2 == backward, minimize_short_gaps=favor_rest,
                reward_recovery=favor_recovery,
            )
            if backward:
                candidate.reverse()
            candidate = _improve_rest(
                candidate, slots, event_per_flight_cap, gear_conflict_pairs or {}, reserve_climb,
            )
            conflicts = _pkg.find_stand_conflicts([hd['heat'] for hd in candidate])
            repeats = sum(
                len(before['competitors'] & after['competitors'])
                for before, after in zip(candidate, candidate[1:])
            )
            left_positions = [i for i, hd in enumerate(candidate) if hd.get('contains_lh')]
            left_blocks = {slots[i].block for i in left_positions}
            missed_blocks = min(left_heats, target_flights) - len(left_blocks)
            dummy_repeats = sum(b == a + 1 for a, b in zip(left_positions, left_positions[1:]))
            score = _pkg._score_ordering(
                candidate, heats_per_flight,
                gear_conflict_pairs=gear_conflict_pairs,
                event_per_flight_cap=event_per_flight_cap, slots=slots,
            )
            quality = (
                len(conflicts), reserve_climb and not _has_climb_slot(candidate),
                repeats, missed_blocks, dummy_repeats, -score,
            )
            if best_quality is None or quality < best_quality:
                best_quality, best_ordered = quality, candidate
        if attempt + 1 >= ordinary and best_quality is not None and not any(best_quality[:-1]):
            break

    return best_ordered


def _improve_rest(
    ordered: list[dict[str, Any]],
    slots: list[_FlightSlot],
    caps: dict[int, int],
    equipment: dict[int, set[int]],
    reserve_climb: bool,
) -> list[dict[str, Any]]:
    """Try nearby swaps after the greedy passes, without changing any roster."""
    from functools import lru_cache

    import services.flight_builder as _pkg

    n = len(ordered)
    order = list(range(n))
    events = [item['heat'].event_id for item in ordered]
    kinds = [getattr(item['event'], 'stand_type', None) for item in ordered]
    starts = [item['competitors'] for item in ordered]
    minimum = [_pkg._get_spacing(item['event'])[0] for item in ordered]
    left = [bool(item.get('contains_lh')) for item in ordered]
    shared = [
        {other for cid in people for other in equipment.get(cid, ())}
        for people in starts
    ]
    counts = Counter((slots[i].block, events[i]) for i in order)
    left_counts = Counter(slots[i].block for i in order if left[i])
    window = _STAND_CONFLICT_GAP

    @lru_cache(maxsize=8192)
    def cost(a: int, b: int, gap: int) -> int | None:
        kind_a = kinds[a]
        kind_b = kinds[b]
        if kind_a and kind_b in _pkg._CONFLICTING_STANDS.get(kind_a, ()):
            return None
        repeated = len(starts[a] & starts[b])
        penalty = 0
        if gap < minimum[b]:
            penalty += repeated * (10 + minimum[b] - gap)
        if gap == 1:
            penalty += repeated * 1000
            penalty += 200 * (left[a] and left[b])
            penalty += 5 * len(shared[a] & starts[b])
            penalty += 2 * (kinds[a] == kinds[b])
        return penalty

    def position_cost(pos: int, candidate: int, other: int) -> int | None:
        penalty = 0
        for k in range(max(0, pos - window + 1), min(n, pos + window)):
            if k == pos or k == other:
                continue
            value = (cost(order[k], candidate, pos - k) if k < pos
                     else cost(candidate, order[k], k - pos))
            if value is None:
                return None
            penalty += value
        if slots[pos].opener and kinds[candidate] == 'springboard':
            penalty -= 3
        if slots[pos].closer and kinds[candidate] == 'hot_saw':
            penalty -= 2
        return penalty

    def allowed(a: int, b: int, origin: int, target: int) -> bool:
        if origin == target:
            return True
        eid = events[a]
        if counts[target, eid] >= caps[eid] and counts[origin, eid] <= caps[eid]:
            return False
        if left[a] and not left[b] and left_counts[target] and left_counts[origin] <= 1:
            return False
        return True

    for _ in range(3):
        changed = False
        for i, a in enumerate(order):
            seen = {events[a]}
            best: int | None = None
            saving = 0
            for j in range(i + 1, min(n, i + window)):
                b = order[j]
                if events[b] == events[a]:
                    break
                if events[b] in seen:
                    continue
                seen.add(events[b])
                if reserve_climb and kinds[a] == 'obstacle_pole' and j > n - window:
                    continue
                origin, target = slots[i].block, slots[j].block
                if not allowed(a, b, origin, target) or not allowed(b, a, target, origin):
                    continue
                after_i = position_cost(i, b, j)
                after_j = position_cost(j, a, i)
                after_pair = cost(b, a, j - i)
                if after_i is None or after_j is None or after_pair is None:
                    continue
                before = (position_cost(i, a, j), position_cost(j, b, i), cost(a, b, j - i))
                improvement = (
                    sum(value if value is not None else 100_000 for value in before)
                    - (after_i + after_j + after_pair)
                )
                if origin != target and left[a] != left[b]:
                    source, dest = (origin, target) if left[a] else (target, origin)
                    if left_counts[source] > 1 and not left_counts[dest]:
                        improvement += 200
                if improvement > saving:
                    saving, best = improvement, j
            if best is not None:
                b = order[best]
                for item, old, new in [(a, i, best), (b, best, i)]:
                    counts[slots[old].block, events[item]] -= 1
                    counts[slots[new].block, events[item]] += 1
                    left_counts[slots[old].block] -= left[item]
                    left_counts[slots[new].block] += left[item]
                order[i], order[best] = b, a
                changed = True
        if not changed:
            break
    return [ordered[i] for i in order]


def _single_pass_optimize(
    event_queues: dict[int, list[dict[str, Any]]],
    event_id_order: list[int],
    heats_per_flight: int,
    gear_conflict_pairs: dict[int, set[int]] | None = None,
    event_per_flight_cap: dict[int, int] | None = None,
    slots: list[_FlightSlot] | None = None,
    reset_buffer: int = 0,
    reserve_climb: bool = False,
    pace_fields: bool = False,
    minimize_short_gaps: bool = False,
    reward_recovery: bool = False,
) -> list[dict[str, Any]]:
    """Execute a single greedy pass through the event queues."""
    import services.flight_builder as _pkg

    field_counts: Counter[str | None] = Counter(
        getattr(hd['event'], 'stand_type', None)
        for queue in event_queues.values() for hd in queue
    )
    fields = _shared_fields(set(field_counts))
    total = sum(field_counts.values())
    left_blocks: set[int] = set()

    def required_slots(field: frozenset[str]) -> int:
        active = [kind for kind in field if field_counts[kind]]
        return sum(field_counts[k] for k in active) + max(0, len(active) - 1) * (_STAND_CONFLICT_GAP - 1)

    initial_work = {field: required_slots(field) for field in fields} if pace_fields else {}
    event_ptrs: dict[int, int] = {eid: 0 for eid in event_id_order}
    ordered: list[dict[str, Any]] = []
    competitor_last_heat: dict[int, int] = {}
    stand_type_last_position: dict[str, int] = {}
    event_last_block: dict[int, int] = {}
    event_heats_in_block: dict[tuple[int, int], int] = {}
    stand_type_last_event: dict[str, tuple[int, int]] = {}

    def recovery_bonus(hd: dict[str, Any], position: int) -> float:
        _, target = _pkg._get_spacing(hd['event'])
        return EVENT_FLIGHT_CAP_SCORE_PENALTY * sum(
            min(target, position - competitor_last_heat.get(cid, -target))
            for cid in hd['competitors']
        )

    def short_starts(hd: dict[str, Any], position: int) -> int:
        minimum, _ = _pkg._get_spacing(hd['event'])
        return sum(
            cid in competitor_last_heat and position - competitor_last_heat[cid] < minimum
            for cid in hd['competitors']
        )

    while True:
        candidates = [
            (eid, event_queues[eid][event_ptrs[eid]])
            for eid in event_id_order
            if event_ptrs[eid] < len(event_queues[eid])
        ]
        if not candidates:
            break

        current_position = len(ordered)
        slot = slots[current_position] if slots else None
        compatible = [
            (eid, hd) for eid, hd in candidates
            if not _stand_blocked(getattr(hd['event'], 'stand_type', None),
                                  stand_type_last_position, current_position)
        ]
        remaining_counts = {
            eid: len(event_queues[eid]) - event_ptrs[eid]
            for eid in event_id_order
        }

        pool = compatible or candidates
        shortfall = {
            kind: _remaining_reset_shortfall(
                fields, field_counts, stand_type_last_position, current_position,
                kind, total - current_position - 1 - reset_buffer,
            )
            for kind in {getattr(hd['event'], 'stand_type', None) for _, hd in pool}
        }
        if reserve_climb and field_counts['obstacle_pole']:
            needed = field_counts['obstacle_pole'] + _STAND_CONFLICT_GAP - 1
            if needed + reset_buffer >= total - current_position:
                for kind in shortfall:
                    shortfall[kind] += int(kind != 'obstacle_pole')
        pace: dict[str, float] = {}
        for field, initial in initial_work.items():
            remaining = required_slots(field)
            expected = initial * (total - current_position) / total
            adjustment = max(-1.0, min(1.0, remaining - expected)) * EVENT_FLIGHT_CAP_PENALTY
            for kind in field:
                pace[kind] = adjustment
        previous = ordered[-1]['competitors'] if ordered else set()
        block = slot.block if slot else current_position // max(1, heats_per_flight)
        dummy_used = block in left_blocks or bool(ordered and ordered[-1].get('contains_lh'))
        scored = [
            (
                -shortfall[getattr(hd['event'], 'stand_type', None)],
                -len(hd['competitors'] & previous),
                -int(bool(hd.get('contains_lh')) and dummy_used),
                -short_starts(hd, current_position) if minimize_short_gaps else 0,
                (recovery_bonus(hd, current_position) if reward_recovery else 0)
                + pace.get(getattr(hd['event'], 'stand_type', None) or '', 0)
                + _pkg._calculate_heat_score(
                    hd['competitors'],
                    competitor_last_heat,
                    current_position,
                    hd['event'],
                    None,
                    heats_per_flight,
                    event_last_block,
                    gear_conflict_pairs=gear_conflict_pairs,
                    previous_heat_comps=ordered[-1]['competitors'] if ordered else set(),
                    event_per_flight_cap=event_per_flight_cap,
                    event_heats_in_block=event_heats_in_block,
                    stand_type_last_event=stand_type_last_event, slot=slot,
                ),
                remaining_counts[eid],
                eid,
                hd,
            )
            for eid, hd in pool
        ]
        *_, best_eid, best_heat_data = max(scored, key=lambda x: x[:-2])

        ordered.append(best_heat_data)
        event_ptrs[best_eid] += 1

        pos = len(ordered) - 1
        for comp_id in best_heat_data['competitors']:
            competitor_last_heat[comp_id] = pos
        stand_type = getattr(best_heat_data['event'], 'stand_type', None)
        field_counts[stand_type] -= 1
        if stand_type:
            stand_type_last_position[stand_type] = pos
        event_id = best_heat_data['heat'].event_id
        if stand_type and event_id is not None:
            stand_type_last_event[stand_type] = (pos, event_id)
        if best_heat_data.get('contains_lh'):
            left_blocks.add(block)
        event_last_block[event_id] = block
        event_heats_in_block[(block, event_id)] = (
            event_heats_in_block.get((block, event_id), 0) + 1
        )

    return ordered


def _score_ordering(
    ordered: list[dict[str, Any]],
    heats_per_flight: int,
    gear_conflict_pairs: dict[int, set[int]] | None = None,
    event_per_flight_cap: dict[int, int] | None = None,
    slots: list[_FlightSlot] | None = None,
) -> float:
    """Compute a quality score for a complete heat ordering. Higher is better."""
    import services.flight_builder as _pkg

    if not ordered:
        return 0.0

    competitor_last: dict[int, int] = {}
    event_blocks_seen: dict[tuple[int, int], bool] = {}
    total = 0.0
    can_vary = len({getattr(hd['event'], 'stand_type', None) for hd in ordered}) > 1

    for pos, hd in enumerate(ordered):
        event = hd['event']
        kind = getattr(event, 'stand_type', None)
        if (can_vary and pos and kind and kind not in {'obstacle_pole', 'speed_climb'}
                and getattr(ordered[pos - 1]['event'], 'stand_type', None) == kind):
            total -= _SAME_STAND_TYPE_PENALTY
        min_sp, target_sp = _pkg._get_spacing(event)
        block = slots[pos].block if slots else pos // max(heats_per_flight, 1)

        for cid in hd['competitors']:
            if cid in competitor_last:
                spacing = pos - competitor_last[cid]
                if spacing < min_sp:
                    total -= 200 + (min_sp - spacing) * 50
                elif spacing >= target_sp:
                    total += 20
                else:
                    total += spacing * 2
            competitor_last[cid] = pos

        block_key = (block, hd['heat'].event_id)
        if block_key not in event_blocks_seen:
            total += 10
            event_blocks_seen[block_key] = True

    if gear_conflict_pairs:
        for pos in range(1, len(ordered)):
            prev_comps = ordered[pos - 1]['competitors']
            curr_comps = ordered[pos]['competitors']
            for cid in curr_comps:
                partner_ids = gear_conflict_pairs.get(cid)
                if partner_ids:
                    overlap = partner_ids & prev_comps
                    if overlap:
                        total -= 200 * len(overlap)

    if heats_per_flight > 0:
        lh_per_block: dict[int, int] = {}
        for pos, hd in enumerate(ordered):
            if hd.get('contains_lh'):
                block = slots[pos].block if slots else pos // heats_per_flight
                lh_per_block[block] = lh_per_block.get(block, 0) + 1
        for count in lh_per_block.values():
            if count > 1:
                total -= 1000 * (count - 1)

    if event_per_flight_cap and heats_per_flight > 0:
        event_heats_per_block: dict[tuple[int, int], int] = {}
        for pos, hd in enumerate(ordered):
            block = slots[pos].block if slots else pos // heats_per_flight
            eid = hd['heat'].event_id
            event_heats_per_block[(block, eid)] = (
                event_heats_per_block.get((block, eid), 0) + 1
            )
        for (_block, eid), count in event_heats_per_block.items():
            cap = event_per_flight_cap.get(eid)
            if cap is not None and count > cap:
                total -= EVENT_FLIGHT_CAP_SCORE_PENALTY * (count - cap)

    prev_by_stand: dict[str, tuple[int, int]] = {}
    for pos, hd in enumerate(ordered):
        st = getattr(hd.get('event'), 'stand_type', None)
        if not st:
            continue
        eid = hd['heat'].event_id
        last = prev_by_stand.get(st)
        if last is not None:
            last_pos, last_eid = last
            if last_eid != eid:
                gap = pos - last_pos
                if gap < _SAME_STAND_TYPE_MIN_GAP:
                    total -= _SAME_STAND_TYPE_PENALTY * (_SAME_STAND_TYPE_MIN_GAP - gap)
        prev_by_stand[st] = (pos, eid)

    return total


def _calculate_heat_score(
    competitors: set[int],
    competitor_last_heat: dict[int, int],
    current_position: int,
    event: Event,
    stand_type_last_position: dict[str, int] | None,
    heats_per_flight: int = 8,
    event_last_block: dict[int, int] | None = None,
    gear_conflict_pairs: dict[int, set[int]] | None = None,
    previous_heat_comps: set[int] | None = None,
    event_per_flight_cap: dict[int, int] | None = None,
    event_heats_in_block: dict[tuple[int, int], int] | None = None,
    stand_type_last_event: dict[str, tuple[int, int]] | None = None,
    slot: _FlightSlot | None = None,
) -> float:
    """Calculate a score for placing a heat at the current position."""
    import services.flight_builder as _pkg

    stand_type = getattr(event, 'stand_type', None)

    if _stand_blocked(stand_type, stand_type_last_position, current_position):
        return -1.0

    min_sp, target_sp = _pkg._get_spacing(event)

    if not competitors:
        return 100.0

    min_spacing = float('inf')
    total_spacing = 0
    competitor_count = 0

    for comp_id in competitors:
        last_heat = competitor_last_heat.get(comp_id)
        if last_heat is not None:
            spacing = current_position - last_heat
            min_spacing = min(min_spacing, spacing)
            total_spacing += spacing
            competitor_count += 1

    if competitor_count == 0:
        score = 1000.0
    elif min_spacing < min_sp:
        penalty = (min_sp - min_spacing) * 100
        score = max(0.0, 50.0 - penalty)
    else:
        avg_spacing = total_spacing / competitor_count
        score = min_spacing * 5 + avg_spacing * 5
        if min_spacing >= target_sp:
            score += 50

    if stand_type == 'springboard' and heats_per_flight > 0:
        if (slot.opener if slot else current_position % heats_per_flight == 0):
            score += 500

    if stand_type == 'hot_saw' and heats_per_flight > 0:
        if (slot.closer if slot else (current_position + 1) % heats_per_flight == 0):
            score += 300

    if event_last_block is not None and heats_per_flight > 0:
        current_block = slot.block if slot else current_position // heats_per_flight
        event_id = getattr(event, 'id', None)
        if event_id is not None:
            last_block = event_last_block.get(event_id)
            if last_block != current_block:
                score += 30

    if gear_conflict_pairs and previous_heat_comps:
        for comp_id in competitors:
            partner_ids = gear_conflict_pairs.get(comp_id)
            if partner_ids:
                overlap = partner_ids & previous_heat_comps
                if overlap:
                    score -= 200 * len(overlap)

    if (event_per_flight_cap is not None and event_heats_in_block is not None
            and heats_per_flight > 0):
        event_id = getattr(event, 'id', None)
        if event_id is not None:
            current_block = slot.block if slot else current_position // heats_per_flight
            cap = event_per_flight_cap.get(event_id)
            if cap is not None:
                already = event_heats_in_block.get((current_block, event_id), 0)
                if already >= cap:
                    score -= EVENT_FLIGHT_CAP_PENALTY * (already - cap + 1)

    if (stand_type and stand_type_last_event is not None):
        last_event_of_stand = stand_type_last_event.get(stand_type)
        if last_event_of_stand is not None:
            last_pos, last_eid = last_event_of_stand
            event_id = getattr(event, 'id', None)
            if event_id is not None and last_eid != event_id:
                gap = current_position - last_pos
                if gap < _SAME_STAND_TYPE_MIN_GAP:
                    score -= _SAME_STAND_TYPE_PENALTY * (_SAME_STAND_TYPE_MIN_GAP - gap)

    return score


def optimize_flight_for_ability(flight: Flight, event: Event) -> None:
    """Reorder heats within a flight to group by ability."""
    if event.stand_type != 'springboard':
        return

    from models.competitor import ProCompetitor

    event_heats = (
        flight.heats.filter_by(event_id=event.id)
        .order_by(Heat.flight_position)
        .all()
    )
    if len(event_heats) <= 1:
        return

    max_per_heat = event.max_stands or 4

    all_comp_ids: list[int] = []
    for heat in event_heats:
        all_comp_ids.extend(heat.get_competitors())

    if not all_comp_ids:
        return

    slow_flag: dict[int, bool] = {}
    for comp in ProCompetitor.query.filter(ProCompetitor.id.in_(all_comp_ids)).all():
        slow_flag[comp.id] = bool(getattr(comp, 'springboard_slow_heat', False))

    normal = [cid for cid in all_comp_ids if not slow_flag.get(cid)]
    slow = [cid for cid in all_comp_ids if slow_flag.get(cid)]

    reordered: list[list[int]] = []
    for i in range(0, len(normal), max_per_heat):
        reordered.append(normal[i:i + max_per_heat])
    for i in range(0, len(slow), max_per_heat):
        reordered.append(slow[i:i + max_per_heat])

    flat_before = all_comp_ids
    flat_after = [cid for group in reordered for cid in group]
    if flat_before == flat_after:
        return

    for idx, heat in enumerate(event_heats):
        if idx < len(reordered):
            group = reordered[idx]
        else:
            group = []
        heat.set_roster(
            'pro', group,
            {comp_id: position
             for position, comp_id in enumerate(group, start=1)},
        )


def insert_axe_throw_finals(tournament: Tournament, top_teams: list[Any]) -> None:
    """Insert Partnered Axe Throw finals into flights."""
    import services.flight_builder as _pkg

    flights = Flight.query.filter_by(tournament_id=tournament.id).order_by(Flight.flight_number).limit(4).all()
    axe_event = tournament.events.filter_by(name='Partnered Axe Throw', event_type='pro').first()

    if not axe_event or not flights:
        return

    for i, _team in enumerate(top_teams[:4]):
        if i < len(flights):
            heat = Heat(
                event_id=axe_event.id,
                heat_number=100 + i,
                run_number=1,
                flight_id=flights[i].id
            )
            _pkg.db.session.add(heat)

    _pkg.db.session.commit()


def get_flight_summary(tournament: Tournament) -> list[dict[str, Any]]:
    """Get a summary of all flights for display."""
    flights = Flight.query.filter_by(tournament_id=tournament.id).order_by(Flight.flight_number).all()

    summaries = []
    for flight in flights:
        heats = flight.heats.all()

        event_counts: dict[str, int] = {}
        for heat in heats:
            event_name = heat.event.display_name if heat.event else 'Unknown'
            event_counts[event_name] = event_counts.get(event_name, 0) + 1

        summaries.append({
            'flight': flight,
            'heat_count': len(heats),
            'event_counts': event_counts,
            'event_variety': len(event_counts),
            'status': flight.status
        })

    return summaries
