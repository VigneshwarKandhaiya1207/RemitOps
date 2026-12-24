"""Ingestion records its runs in the audit log, without being able to read it.

Revision ID: 0008
Revises: 0007

A run's audit entry is saved in the same transaction as its documents, so remitops_ingest must be
able to add entries. It is given INSERT on the three columns a writer may choose, as the
application has (0003), and nothing more: it still reads no entry.

- The chain trigger reads the latest entry's hash. It now runs as its owner (SECURITY DEFINER), so
  a writer that may not read the log can still add to it. Its search_path is already pinned to
  pg_catalog, and every name in it is schema-qualified, so a caller cannot slip in a function of
  their own. For the application nothing changes: it could already read the log.
- Each role writes only its own events. A new trigger refuses any event but knowledge.* from the
  ingest role, so it cannot forge a sign-in, and refuses knowledge.* from the application, so the
  API cannot claim that a source was ingested or refused. It runs before the chain trigger
  (triggers fire in name order), so a refused entry never reaches the chain. The owner, which
  migrates and verifies, is not limited.
"""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

UPGRADE = (
    "GRANT INSERT (event, subject, details) ON remitops.audit_log TO remitops_ingest",
    "ALTER FUNCTION remitops.audit_log_chain() SECURITY DEFINER",
    """
    CREATE FUNCTION remitops.audit_log_allowed_event() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog
    AS $$
    BEGIN
        IF current_user = 'remitops_ingest' AND NOT starts_with(NEW.event, 'knowledge.') THEN
            RAISE EXCEPTION 'remitops_ingest may record only knowledge.* events'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF current_user = 'remitops_app' AND starts_with(NEW.event, 'knowledge.') THEN
            RAISE EXCEPTION 'knowledge.* events are recorded by ingestion only'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END
    $$
    """,
    # "allowed" sorts before "chain": this trigger fires first.
    """
    CREATE TRIGGER audit_log_allowed_event BEFORE INSERT ON remitops.audit_log
    FOR EACH ROW EXECUTE FUNCTION remitops.audit_log_allowed_event()
    """,
)

DOWNGRADE = (
    "DROP TRIGGER audit_log_allowed_event ON remitops.audit_log",
    "DROP FUNCTION remitops.audit_log_allowed_event()",
    "ALTER FUNCTION remitops.audit_log_chain() SECURITY INVOKER",
    "REVOKE INSERT (event, subject, details) ON remitops.audit_log FROM remitops_ingest",
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
