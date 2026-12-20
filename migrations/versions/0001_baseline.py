"""Baseline: who may do what inside the remitops schema.

Revision ID: 0001
Revises:

The bootstrap (python -m remitops.core.db_bootstrap) created the roles and the schema. This sets
the rules every later migration inherits: objects the migrator creates are usable by the app for
data (never for schema changes), functions are not executable by everyone, and Supabase's Data
API roles get nothing. Names are written out in full: migrations are frozen snapshots.
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

UPGRADE = (
    # Nobody but the owner and the app may even look inside the schema.
    "REVOKE ALL ON SCHEMA remitops FROM PUBLIC",
    "GRANT USAGE ON SCHEMA remitops TO remitops_app",
    # Default privileges apply to every object the migrator creates from now on: no grant to
    # forget in later migrations. Data only; tables can tighten this (e.g. an append-only log).
    "ALTER DEFAULT PRIVILEGES IN SCHEMA remitops"
    " GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO remitops_app",
    "ALTER DEFAULT PRIVILEGES IN SCHEMA remitops GRANT USAGE, SELECT ON SEQUENCES TO remitops_app",
    # Postgres lets every role execute new functions. Per-schema defaults can only add to the
    # global ones, so the revoke is global (for the migrator's objects), the grant per schema.
    "ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC",
    "ALTER DEFAULT PRIVILEGES IN SCHEMA remitops GRANT EXECUTE ON FUNCTIONS TO remitops_app",
    # Supabase's Data API roles, where they exist (not in a plain Postgres): defence in depth
    # on top of the Data API being switched off.
    """
    DO $$
    DECLARE
        api_role text;
    BEGIN
        FOREACH api_role IN ARRAY ARRAY['anon', 'authenticated', 'service_role'] LOOP
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = api_role) THEN
                EXECUTE 'REVOKE ALL ON SCHEMA remitops FROM ' || quote_ident(api_role);
                EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA remitops REVOKE ALL ON TABLES FROM '
                    || quote_ident(api_role);
                EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA remitops REVOKE ALL ON SEQUENCES FROM '
                    || quote_ident(api_role);
                EXECUTE 'ALTER DEFAULT PRIVILEGES IN SCHEMA remitops REVOKE ALL ON FUNCTIONS FROM '
                    || quote_ident(api_role);
            END IF;
        END LOOP;
    END
    $$
    """,
)

# The Data API revocations are deliberately not reversed: downgrading must never open access.
DOWNGRADE = (
    "ALTER DEFAULT PRIVILEGES IN SCHEMA remitops REVOKE EXECUTE ON FUNCTIONS FROM remitops_app",
    "ALTER DEFAULT PRIVILEGES GRANT EXECUTE ON FUNCTIONS TO PUBLIC",
    "ALTER DEFAULT PRIVILEGES IN SCHEMA remitops"
    " REVOKE USAGE, SELECT ON SEQUENCES FROM remitops_app",
    "ALTER DEFAULT PRIVILEGES IN SCHEMA remitops"
    " REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM remitops_app",
    "REVOKE USAGE ON SCHEMA remitops FROM remitops_app",
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
