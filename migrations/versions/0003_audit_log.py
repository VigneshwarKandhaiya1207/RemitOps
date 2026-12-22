"""The audit log: entries are only ever added, and each one holds the hash of the one before.

Revision ID: 0003
Revises: 0002

The database fills in each entry's number, time and hashes, one entry at a time, so neither the
application nor two simultaneous writers can split or bend the chain. The application may add and
read entries, nothing else; a trigger stops changes and deletions by the owner as well. The owner
could still remove that trigger and rewrite the chain: what the chain cannot prevent, the check
in remitops.audit.verify makes visible against a copy of the latest hash kept elsewhere.

How an entry is hashed, in remitops.audit.verify too: every field as "<length in bytes>:<text>",
joined, then SHA-256. The time is in UTC with microseconds: 2026-12-22T09:30:00.123456Z.
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

UPGRADE = (
    # details is text, not jsonb: jsonb would store it in another form than the one hashed.
    r"""
    CREATE TABLE remitops.audit_log (
        id bigint PRIMARY KEY,
        occurred_at timestamptz NOT NULL,
        event text NOT NULL CHECK (event ~ '^[a-z]+(\.[a-z_]+)+$'),
        subject text CHECK (subject <> ''),
        details text NOT NULL CHECK (jsonb_typeof(details::jsonb) = 'object'),
        prev_hash text NOT NULL,
        hash text NOT NULL
    )
    """,
    """
    CREATE FUNCTION remitops.audit_field(value text) RETURNS text
    LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog
    AS $$ SELECT octet_length(value)::text || ':' || value $$
    """,
    """
    CREATE FUNCTION remitops.audit_log_chain() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog
    AS $$
    DECLARE
        last_id bigint;
        last_hash text;
    BEGIN
        -- One entry at a time, until the transaction ends: otherwise two entries could both
        -- follow the same one. Held to commit, so keep transactions with audit entries short.
        PERFORM pg_advisory_xact_lock(hashtext('remitops.audit_log'));
        SELECT a.id, a.hash INTO last_id, last_hash
            FROM remitops.audit_log a ORDER BY a.id DESC LIMIT 1;
        NEW.id := coalesce(last_id, 0) + 1;  -- not a sequence: a gap must mean a removed entry
        NEW.prev_hash := coalesce(last_hash, repeat('0', 64));
        NEW.occurred_at := clock_timestamp();
        NEW.hash := encode(sha256(convert_to(
            remitops.audit_field(NEW.prev_hash)
            || remitops.audit_field(NEW.id::text)
            || remitops.audit_field(to_char(
                NEW.occurred_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
            || remitops.audit_field(NEW.event)
            || remitops.audit_field(coalesce(NEW.subject, ''))
            || remitops.audit_field(NEW.details),
            'UTF8')), 'hex');
        RETURN NEW;
    END
    $$
    """,
    """
    CREATE TRIGGER audit_log_chain BEFORE INSERT ON remitops.audit_log
    FOR EACH ROW EXECUTE FUNCTION remitops.audit_log_chain()
    """,
    """
    CREATE FUNCTION remitops.audit_log_append_only() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog
    AS $$ BEGIN RAISE EXCEPTION 'audit_log is append-only: % refused', TG_OP; END $$
    """,
    """
    CREATE TRIGGER audit_log_append_only BEFORE UPDATE OR DELETE ON remitops.audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION remitops.audit_log_append_only()
    """,
    """
    CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON remitops.audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION remitops.audit_log_append_only()
    """,
    # The baseline's default privileges grant every change; the application may only add, and
    # only the three columns that the database does not fill in.
    "REVOKE INSERT, UPDATE, DELETE ON remitops.audit_log FROM remitops_app",
    "GRANT INSERT (event, subject, details) ON remitops.audit_log TO remitops_app",
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TABLE remitops.audit_log")
    op.execute("DROP FUNCTION remitops.audit_log_chain()")
    op.execute("DROP FUNCTION remitops.audit_log_append_only()")
    op.execute("DROP FUNCTION remitops.audit_field(text)")
