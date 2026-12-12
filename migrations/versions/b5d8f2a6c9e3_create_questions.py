"""create questions (issue #89)

Additive: a new table, nothing existing changes. `status` is TEXT with a CHECK rather than a
Postgres enum.

Revision ID: b5d8f2a6c9e3
Revises: a9c4e1f7b3d2
Create Date: 2026-12-12 19:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "b5d8f2a6c9e3"
down_revision: Union[str, Sequence[str], None] = "a9c4e1f7b3d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "questions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("user_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("artwork_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("artworks.id", ondelete="SET NULL")),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="open"),
        sa.Column("answer", sa.Text()),
        sa.Column("answered_at", sa.DateTime(timezone=True)),
        sa.Column("answered_by", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.CheckConstraint("status IN ('open','answered','closed')", name="questions_status_valid"),
        sa.CheckConstraint(
            "status <> 'answered' OR (answer IS NOT NULL AND answered_at IS NOT NULL)",
            name="questions_answered_has_answer",
        ),
        sa.CheckConstraint("length(message) BETWEEN 1 AND 2000", name="questions_message_length"),
    )
    op.create_index(
        "questions_user_recent", "questions",
        ["user_id", sa.text("created_at DESC"), sa.text("id DESC")],
    )
    op.create_index("questions_status_recent", "questions", ["status", sa.text("created_at DESC")])


def downgrade() -> None:
    op.drop_table("questions")
