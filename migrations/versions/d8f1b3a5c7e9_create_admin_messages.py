"""create admin_messages (issue #100)

Additive: a new table for the history of messages sent from the admin panel; nothing existing
changes. Its primary key is the send token, which makes a send happen at most once.

Revision ID: d8f1b3a5c7e9
Revises: b5d8f2a6c9e3
Create Date: 2026-12-13 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "d8f1b3a5c7e9"
down_revision: Union[str, Sequence[str], None] = "b5d8f2a6c9e3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "admin_messages",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("sender_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("sender_email", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("link_url", sa.Text()),
        sa.Column("audience", sa.Text(), nullable=False),
        sa.Column("recipient_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.CheckConstraint("length(title) BETWEEN 1 AND 100", name="admin_messages_title_length"),
        sa.CheckConstraint("length(body) BETWEEN 1 AND 500", name="admin_messages_body_length"),
        sa.CheckConstraint("audience IN ('everyone','artists','collectors','selected')",
                           name="admin_messages_audience"),
        sa.CheckConstraint("recipient_count > 0", name="admin_messages_recipient_count"),
    )
    op.create_index(
        "admin_messages_recent", "admin_messages",
        [sa.text("created_at DESC"), sa.text("id DESC")],
    )


def downgrade() -> None:
    op.drop_table("admin_messages")
