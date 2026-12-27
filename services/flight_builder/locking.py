"""Schedule locking and SQLite writer serialization."""

from __future__ import annotations

import threading
from contextlib import contextmanager
from functools import wraps
from typing import Any, Callable, Iterator, TypeVar

from models import Tournament

_F = TypeVar('_F', bound=Callable[..., Any])

# SQLite ignores SELECT FOR UPDATE. Keep every schedule writer serialized by
# tournament within this process while PostgreSQL uses a stable Tournament row
# as the first lock in every write transaction.
_sqlite_schedule_locks_guard = threading.Lock()
_sqlite_schedule_locks: dict[tuple[str, int], threading.RLock] = {}


@contextmanager
def sqlite_schedule_writer_guard(tournament_or_id: Tournament | int) -> Iterator[None]:
    """Serialize one tournament's schedule writers when the backend is SQLite."""
    import services.flight_builder as _pkg

    tournament_id = int(tournament_or_id if isinstance(tournament_or_id, int) else tournament_or_id.id)
    bind = _pkg.db.session.get_bind()
    if bind.dialect.name != 'sqlite':
        yield
        return

    engine = getattr(bind, 'engine', bind)
    lock_key = (str(getattr(engine, 'url', engine)), tournament_id)
    with _sqlite_schedule_locks_guard:
        lock = _sqlite_schedule_locks.setdefault(lock_key, threading.RLock())
    with lock:
        yield


def serialize_sqlite_schedule_writer(func: _F) -> _F:
    """Hold SQLite's per-tournament writer guard for an entire entry point."""
    @wraps(func)
    def serialized(*args: Any, **kwargs: Any) -> Any:
        tournament_or_id = args[0] if args else (
            kwargs.get('tournament')
            or kwargs.get('tournament_id')
            or kwargs.get('target_tournament_id')
        )
        if tournament_or_id is None:
            raise TypeError(
                f'{func.__name__} requires a tournament or tournament_id'
            )
        with sqlite_schedule_writer_guard(tournament_or_id):
            return func(*args, **kwargs)

    return serialized  # type: ignore[return-value]


def lock_tournament_schedule(tournament_or_id: Tournament | int) -> Tournament:
    """Acquire the canonical PostgreSQL parent lock for a schedule write."""
    tournament_id = int(tournament_or_id if isinstance(tournament_or_id, int) else tournament_or_id.id)
    return (
        Tournament.query
        .filter_by(id=tournament_id)
        .order_by(Tournament.id)
        .populate_existing()
        .with_for_update()
        .one()
    )
