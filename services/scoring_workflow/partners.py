"""Competitor lookup and partnered-event display name resolution."""

from __future__ import annotations

from models import Event, EventResult
from models.competitor import CollegeCompetitor, ProCompetitor


def _normalize_competitor_ids(competitor_ids: list[object]) -> list[int]:
    normalized: list[int] = []
    for entry in competitor_ids:
        if isinstance(entry, dict):
            entry = entry.get('id')
        if entry in (None, ''):
            continue
        if isinstance(entry, (int, float, str)):
            normalized.append(int(entry))
        else:
            normalized.append(int(str(entry)))
    return normalized


def competitor_lookup_for_event(event: Event, competitor_ids: list[int]) -> dict[int, object]:
    normalized_ids = _normalize_competitor_ids(list(competitor_ids))
    if event.event_type == 'college':
        comps: list[object] = list(
            CollegeCompetitor.query.filter(CollegeCompetitor.id.in_(normalized_ids)).all()
        )
    else:
        comps = list(
            ProCompetitor.query.filter(ProCompetitor.id.in_(normalized_ids)).all()
        )
    return {c.id: c for c in comps}  # type: ignore[attr-defined]


def event_partner_pool(event: Event) -> dict[int, object]:
    """Every competitor enrolled in `event`, keyed by id, for partner resolution.

    The heat-local pool is NOT sufficient and the difference is not marginal.
    Measured against the real 2026 mirror, across all eight partnered events:

        pool                      claims resolved
        heat-local                 80 of 146
        event-enrolled            145 of 146

    Two separate reasons for the gap.  Peavey Log Roll, Pulp Toss and Partnered
    Axe Throw carry 53 claims between them and have no heats generated at all,
    so a heat-local lookup has nothing to match against.  And on pro Double Buck
    two of twenty-four pairs are split across heats, which the heat-local pool
    also cannot see.

    Sources unioned here: every heat's competitor list, plus every existing
    EventResult row for the event.  The second source matters after a heat undo,
    which deletes result rows, and the first matters before any row exists.
    """
    import services.scoring_workflow as _pkg

    ids: set[int] = set()
    for heat in event.heats.all():
        ids.update(_normalize_competitor_ids(heat.get_competitors() or []))
    rows = _pkg.db.session.query(EventResult.competitor_id).filter(
        EventResult.event_id == event.id,
        EventResult.competitor_type == event.event_type,
    ).all()
    for (cid,) in rows:
        if cid is not None:
            ids.add(int(cid))
    return _pkg.competitor_lookup_for_event(event, sorted(ids))


def resolve_partner_display_name(event: Event, comp: object, pool: dict[int, object]) -> str:
    """Return the DISPLAY NAME of `comp`'s partner in `event`, or ''.

    Display name, not bare name, and that choice is load-bearing.
    scoring_engine._pair_key_for is::

        frozenset((result.competitor_name, result.partner_name))

    and `competitor_name` is written as ``comp.display_name`` everywhere.
    ProCompetitor.display_name is the bare name, so the two conventions coincide
    for pro and nobody has had to choose before.  CollegeCompetitor.display_name
    is ``'Nell Horgan (FVC-A)'``.  The claimed partner strings stored in
    ``college_competitors.partners`` are bare, mixed-case first names
    (``"Teagan"``, ``"GREER"``, ``"MATEO"``).  Writing the claim through
    verbatim, which is what the importer does and what the backlog prescribed,
    would produce::

        Greer's row : {"Greer Swoboda (MSU-A)", "Teagan"}
        Teagan's row: {"Teagan Wigen (MSU-A)", "GREER"}

    Those frozensets are never equal, so the pair never collapses and the fix
    would appear to work while changing nothing.  Resolving to the partner's
    display_name makes both rows carry {"Greer Swoboda (MSU-A)",
    "Teagan Wigen (MSU-A)"} and the engine collapses them with no change to the
    ranking code.

    It is also the invariant scratch_cascade.py:143 already assumes, where the
    partner's row is looked up by ``competitor_name == fr.partner_name``.

    Resolution uses the app's own three-tier matcher (exact, first-token,
    Levenshtein <= 2) so ``"GREER"`` finds ``"Greer Swoboda"``.  Returns '' on
    no match or ambiguity; callers must treat '' as "leave the stored value
    alone" so a resolution failure never erases a good imported value.
    """
    from services.partner_resolver import (
        _resolve_partner_name_local,
        lookup_partner_cid,
    )

    if comp is None:
        return ''
    claimed = _resolve_partner_name_local(comp, event)
    if not claimed:
        return ''
    partner_id = lookup_partner_cid(claimed, pool, comp.id)  # type: ignore[attr-defined]
    if partner_id is not None and partner_id in pool:
        return str(pool[partner_id].display_name)  # type: ignore[attr-defined]
    return ''


def existing_results_for_event(event: Event, competitor_ids: list[int]) -> dict[int, EventResult]:
    normalized_ids = _normalize_competitor_ids(list(competitor_ids))
    rows = EventResult.query.filter(
        EventResult.event_id == event.id,
        EventResult.competitor_id.in_(normalized_ids),
        EventResult.competitor_type == event.event_type,
    ).all()
    return {r.competitor_id: r for r in rows}
