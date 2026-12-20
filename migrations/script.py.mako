"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}

Migrations are frozen snapshots: write role and schema names out in full rather than importing
them from application code, so a later rename cannot change what an old migration did.
"""

from alembic import op

revision = ${repr(up_revision)}
down_revision = ${repr(down_revision)}
branch_labels = None
depends_on = None


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    ${downgrades if downgrades else "pass"}
