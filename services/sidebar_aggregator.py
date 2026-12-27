"""Sidebar aggregator helpers — small, cached counts surfaced in the
collapsible tournament sidebar (templates/_sidebar.html).

Lives here so app.py's inject_strings context processor doesn't carry DB
query logic — CLAUDE.md §6 says "Do not create new database logic in
app.py — all DB logic belongs in models/ or services/". The previous
inline Heat.query.join(...) inside the context processor coupled app.py
to ORM internals and ran on every templated request.
"""

from __future__ import annotations


def unscored_heats_count(tournament_id: int) -> int:
    """Count pending heats for a tournament (sidebar badge data).

    Returns 0 on any failure — context-processor callers must never raise.
    The query joins Heat → Event so heats with the wrong tournament_id are
    excluded; the join also defends against stale Heat rows whose Event
    was deleted (left-join semantics aren't needed here, just count).
    """
    if not tournament_id:
        return 0
    try:
        from models import Event, Heat

        return (
            Heat.query.join(Event, Heat.event_id == Event.id)
            .filter(Event.tournament_id == int(tournament_id), Heat.status == "pending")
            .count()
        )
    except Exception:
        return 0


def sidebar_context(tournament_id: int | None, *, include_unscored: bool = True) -> dict[str, object]:
    """Return tournament-scoped sidebar counts and flags without Jinja ORM calls.

    Splits unscored heat badges between Friday (college) and Saturday (pro),
    checks whether saw_hand events exist for the Saw Block Status link, and
    surfaces STRATHMARK settlement outbox health counts.
    """
    defaults: dict[str, object] = {
        "unscored_college_heats": 0,
        "unscored_pro_heats": 0,
        "has_saw_hand_events": False,
        "shadow_outbox_pending": 0,
        "shadow_outbox_failed": 0,
    }
    if not tournament_id:
        return defaults

    try:
        tid = int(tournament_id)
    except (TypeError, ValueError):
        return defaults

    result = dict(defaults)

    if include_unscored:
        try:
            from sqlalchemy import func

            from database import db
            from models import Event, Heat

            rows = (
                db.session.query(Event.event_type, func.count(Heat.id))
                .join(Heat, Heat.event_id == Event.id)
                .filter(Event.tournament_id == tid, Heat.status == "pending")
                .group_by(Event.event_type)
                .all()
            )
            counts = {event_type: int(cnt or 0) for event_type, cnt in rows}
            result["unscored_college_heats"] = counts.get("college", 0)
            result["unscored_pro_heats"] = counts.get("pro", 0)
        except Exception:
            pass

    try:
        from models import Event

        result["has_saw_hand_events"] = (
            Event.query.filter_by(tournament_id=tid, stand_type="saw_hand").first() is not None
        )
    except Exception:
        pass

    try:
        from sqlalchemy import func

        from database import db
        from models.shadow_handicap import ShadowHandicapRun, ShadowSettlementOutbox

        outbox_rows = (
            db.session.query(ShadowSettlementOutbox.delivery_status, func.count(ShadowSettlementOutbox.id))
            .join(ShadowHandicapRun, ShadowSettlementOutbox.run_id == ShadowHandicapRun.id)
            .filter(
                ShadowHandicapRun.tournament_id == tid,
                ShadowSettlementOutbox.delivery_status.in_(("pending", "retryable-failed")),
            )
            .group_by(ShadowSettlementOutbox.delivery_status)
            .all()
        )
        outbox_counts = {status: int(cnt or 0) for status, cnt in outbox_rows}
        result["shadow_outbox_pending"] = outbox_counts.get("pending", 0)
        result["shadow_outbox_failed"] = outbox_counts.get("retryable-failed", 0)
    except Exception:
        pass

    return result
