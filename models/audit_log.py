"""Audit log model for critical state changes."""
import sqlalchemy as sa

from database import BaseModel, db
from services.time_utils import utc_now_naive


class AuditLog(BaseModel):
    """Immutable audit entries for security-sensitive actions."""

    __tablename__ = 'audit_logs'
    __table_args__ = (
        db.Index('ix_audit_logs_created_at', 'created_at'),
        db.Index('ix_audit_logs_actor', 'actor_user_id'),
        db.Index('ix_audit_logs_action', 'action'),
    )

    id = db.Column(db.Integer, primary_key=True)
    actor_user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    action = db.Column(db.String(80), nullable=False)
    entity_type = db.Column(db.String(80), nullable=False)
    entity_id = db.Column(db.Integer, nullable=True)
    ip_address = db.Column(db.String(64), nullable=True)
    user_agent = db.Column(db.String(255), nullable=True)
    details_json = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now_naive)


def _reject_audit_log_mutation(_mapper, _connection, target):
    raise ValueError(f'{type(target).__name__} is append-only')


sa.event.listen(AuditLog, 'before_update', _reject_audit_log_mutation)
sa.event.listen(AuditLog, 'before_delete', _reject_audit_log_mutation)

for _operation in ('UPDATE', 'DELETE'):
    _trigger_name = f'trg_audit_logs_append_only_{_operation.lower()}'
    sa.event.listen(
        AuditLog.__table__,
        'after_create',
        sa.DDL(
            f"""
            CREATE TRIGGER {_trigger_name}
            BEFORE {_operation} ON audit_logs
            BEGIN
                SELECT RAISE(ABORT, 'audit_logs is append-only');
            END
            """
        ).execute_if(dialect='sqlite'),
    )

