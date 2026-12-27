"""
Database setup and initialization for the Missoula Pro Am Tournament Manager.
"""
import logging
from typing import TYPE_CHECKING, Any, ClassVar

from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy

if TYPE_CHECKING:
    class BaseModel:
        query: ClassVar[Any]
        __tablename__: ClassVar[str]
        __table__: ClassVar[Any]
        id: Any

        def __init__(self, **kwargs: Any) -> None: ...

    class _SQLAlchemy:
        Model: ClassVar[type[BaseModel]]

        def __getattr__(self, name: str) -> Any: ...
        def init_app(self, app: Any) -> None: ...

    db: _SQLAlchemy
else:
    db = SQLAlchemy()
    BaseModel = db.Model
migrate = Migrate()

logger = logging.getLogger(__name__)


def init_db(app):
    """Initialize the database with the Flask app."""
    db.init_app(app)
    migrate.init_app(app, db)
    # Import all models to register them with SQLAlchemy
    from models import (  # noqa: F401
        AuditLog,
        BackgroundJob,
        CollegeCompetitor,
        Event,
        EventResult,
        Flight,
        Heat,
        HeatAssignment,
        PayoutTemplate,
        ProCompetitor,
        ProEventRank,
        SchoolCaptain,
        Team,
        Tournament,
        User,
        WoodConfig,
    )

    # Migrations are handled by Railway's releaseCommand (`flask db upgrade`
    # in railway.toml) — NOT at app startup.  Running migrations here caused a
    # race condition: Railway's releaseCommand and the app boot competed for the
    # migration lock, sometimes leaving the schema in an inconsistent state.
    #
    # For local dev, run `flask db upgrade` manually before starting the app.
