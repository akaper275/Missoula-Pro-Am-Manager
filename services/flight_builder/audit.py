"""Post-flight-construction audit report."""

from __future__ import annotations

from typing import Any

from models import Flight, Heat, Tournament


def build_flight_audit_report(tournament: Tournament) -> dict[str, Any]:
    """
    Build a post-flight-construction audit report.

    Checks:
    1. Sequential heat order within each event.
    2. Competitor spacing violations.
    3. Per-competitor spacing statistics.
    4. Event variety per flight.
    5. Gear sharing adjacency conflicts.
    6. Physical stand conflicts in the global show order.
    """
    import services.flight_builder as _pkg

    flights = Flight.query.filter_by(tournament_id=tournament.id).order_by(Flight.flight_number).all()
    if not flights:
        return {'error': 'No flights built yet.'}

    flight_ids = [f.id for f in flights]
    flight_lookup = {f.id: f for f in flights}
    batched_heats = (
        Heat.query
        .filter(Heat.flight_id.in_(flight_ids))
        .order_by(Heat.flight_id, Heat.flight_position)
        .all()
    )
    batched_heats.sort(
        key=lambda h: (
            flight_lookup[h.flight_id].flight_number,
            h.flight_position if h.flight_position is not None else 0,
        )
    )
    identities = {
        a.uid: {'competitor_id': a.competitor_id, 'competitor_type': a.competitor_type}
        for heat in batched_heats for a in heat.assignments
    }
    all_heat_data = [
        {
            'heat': heat,
            'event': heat.event,
            'flight_number': flight_lookup[heat.flight_id].flight_number,
            'flight_position': heat.flight_position,
            'competitors': [a.uid for a in heat.assignments],
        } for heat in batched_heats
    ]

    stand_conflicts = _pkg.find_stand_conflicts(batched_heats)
    sequential_violations = _pkg.event_sequence_violations(batched_heats)

    competitor_spacings: dict[Any, list[int]] = {}
    spacing_violations: list[dict[str, Any]] = []
    for assignment, first, second, minimum in _pkg.competitor_intervals(batched_heats):
        spacing = second - first
        competitor_spacings.setdefault(assignment.uid, []).append(spacing)
        if spacing < minimum:
            event = batched_heats[second].event
            spacing_violations.append({
                **identities[assignment.uid],
                'position_1': first,
                'position_2': second,
                'spacing': spacing,
                'required': minimum,
                'event': event.display_name if event else '?',
            })

    competitor_stats: list[dict[str, Any]] = []
    for cid, spacings in competitor_spacings.items():
        competitor_stats.append({
            **identities[cid],
            'appearances': len(spacings) + 1,
            'min_spacing': min(spacings),
            'avg_spacing': round(sum(spacings) / len(spacings), 1),
            'max_spacing': max(spacings),
        })
    all_spacings = [s for sl in competitor_spacings.values() for s in sl]
    avg_spacing_overall = round(sum(all_spacings) / len(all_spacings), 2) if all_spacings else 0

    variety_report: list[dict[str, Any]] = []
    for flight in flights:
        flight_heats = [hd for hd in all_heat_data if hd['flight_number'] == flight.flight_number]
        distinct_events = len({hd['heat'].event_id for hd in flight_heats})
        variety_report.append({
            'flight_number': flight.flight_number,
            'heat_count': len(flight_heats),
            'distinct_events': distinct_events,
        })

    gear_adjacency_warnings: list[dict[str, Any]] = []
    for i in range(len(all_heat_data) - 1):
        curr_comps = set(all_heat_data[i]['competitors'])
        next_comps = set(all_heat_data[i + 1]['competitors'])
        overlap = curr_comps & next_comps
        if not overlap:
            continue
        for cid in overlap:
            gear_adjacency_warnings.append({
                **identities[cid],
                'position': i,
                'next_position': i + 1,
                'type': 'back_to_back',
            })

    return {
        'total_heats': len(all_heat_data),
        'total_flights': len(flights),
        'sequential_violations': sequential_violations,
        'passes_sequential': len(sequential_violations) == 0,
        'spacing_violations': spacing_violations,
        'spacing_violation_count': len(spacing_violations),
        'passes_spacing': len(spacing_violations) == 0,
        'avg_competitor_spacing': avg_spacing_overall,
        'competitor_stats': sorted(competitor_stats, key=lambda x: x['min_spacing']),
        'variety_per_flight': variety_report,
        'gear_adjacency_warnings': gear_adjacency_warnings,
        'stand_conflicts': stand_conflicts,
        'passes_stand_conflicts': len(stand_conflicts) == 0,
    }
