"""Enforce append-only immutability on audit_logs.

Revision ID: c9d0e1f2a3b4
Revises: b7c8d9e0f1a2
Create Date: 2026-12-29

Installs BEFORE UPDATE / BEFORE DELETE database triggers on audit_logs for both
PostgreSQL and SQLite so security audit records cannot be mutated or deleted.
"""

from alembic import op


revision = "c9d0e1f2a3b4"
down_revision = "b7c8d9e0f1a2"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(
            """
            CREATE FUNCTION public.reject_audit_log_mutation()
            RETURNS trigger
            LANGUAGE plpgsql
            SET search_path = ''
            AS $$
            BEGIN
                RAISE EXCEPTION 'audit_logs is append-only';
            END;
            $$
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_audit_logs_append_only
            BEFORE UPDATE OR DELETE ON public.audit_logs
            FOR EACH ROW EXECUTE FUNCTION public.reject_audit_log_mutation()
            """
        )
    elif bind.dialect.name == "sqlite":
        op.execute(
            """
            CREATE TRIGGER trg_audit_logs_append_only_update
            BEFORE UPDATE ON audit_logs
            BEGIN
                SELECT RAISE(ABORT, 'audit_logs is append-only');
            END
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_audit_logs_append_only_delete
            BEFORE DELETE ON audit_logs
            BEGIN
                SELECT RAISE(ABORT, 'audit_logs is append-only');
            END
            """
        )


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS trg_audit_logs_append_only ON public.audit_logs")
        op.execute("DROP FUNCTION IF EXISTS public.reject_audit_log_mutation()")
    elif bind.dialect.name == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS trg_audit_logs_append_only_update")
        op.execute("DROP TRIGGER IF EXISTS trg_audit_logs_append_only_delete")
