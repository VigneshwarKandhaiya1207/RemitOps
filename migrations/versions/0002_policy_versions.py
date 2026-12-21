"""Every version of the policy that was ever deployed, with its rules.

Revision ID: 0002
Revises: 0001

Written by the deployment, as the migrator. The application may only read it: the default
privileges of the baseline would let it write as well, so those are taken back here.
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

UPGRADE = (
    # content is text, not jsonb: jsonb would store the rules in another form, and the
    # fingerprint could no longer be checked.
    """
    CREATE TABLE remitops.policy_versions (
        version text PRIMARY KEY,
        fingerprint text NOT NULL,
        content text NOT NULL,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT policy_versions_fingerprint_matches_content
            CHECK (fingerprint = encode(sha256(convert_to(content, 'UTF8')), 'hex'))
    )
    """,
    "REVOKE INSERT, UPDATE, DELETE ON remitops.policy_versions FROM remitops_app",
)


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TABLE remitops.policy_versions")
