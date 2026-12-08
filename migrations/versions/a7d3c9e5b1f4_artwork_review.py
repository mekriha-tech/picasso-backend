"""artwork approval: pending_review status, review note, review audit (issue #59)

`ALTER TYPE ... ADD VALUE` runs in an autocommit block: Postgres refuses to use a new enum value in
the transaction that added it (and older servers refuse the statement inside any transaction). The
block commits whatever ran before it, so a failure later in this file leaves the enum value behind;
IF NOT EXISTS makes the retry safe, and the columns are added together in the transaction after.

Revision ID: a7d3c9e5b1f4
Revises: e2a7c4f9b6d1
Create Date: 2026-12-08 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'a7d3c9e5b1f4'
down_revision: Union[str, Sequence[str], None] = 'e2a7c4f9b6d1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TYPE artwork_status ADD VALUE IF NOT EXISTS 'pending_review' AFTER 'draft'"
        )
    op.add_column('artworks', sa.Column('review_note', sa.Text(), nullable=True))
    op.add_column('artworks', sa.Column('submitted_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        'admin_audit_log', sa.Column('artwork_id', postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.create_foreign_key(
        'admin_audit_log_artwork_id_fkey', 'admin_audit_log', 'artworks',
        ['artwork_id'], ['id'], ondelete='SET NULL',
    )


def downgrade() -> None:
    # Postgres cannot drop an enum value, so `pending_review` stays in the type (re-upgrading is
    # safe). No row may keep it, because older code cannot read it.
    op.execute("UPDATE artworks SET status = 'draft' WHERE status = 'pending_review'")
    op.drop_constraint('admin_audit_log_artwork_id_fkey', 'admin_audit_log', type_='foreignkey')
    op.drop_column('admin_audit_log', 'artwork_id')
    op.drop_column('artworks', 'submitted_at')
    op.drop_column('artworks', 'review_note')
