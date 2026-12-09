"""lightweight artist application: phone, contact_email, optional location and medium (issue #76)

Additive. artist_applications gains nullable phone and contact_email, and location / primary_medium
stop being NOT NULL so a collector can apply with just a name and a phone number. Existing rows are
untouched and stay valid (and approvable).

Downgrade restores NOT NULL on location and primary_medium, backfilling NULLs with '' first so it
cannot fail on rows created after the upgrade; phone and contact_email are dropped with their data.

Revision ID: d6b2f8a4c1e7
Revises: c5a9e3d7b1f6
Create Date: 2026-12-09 15:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "d6b2f8a4c1e7"
down_revision: Union[str, None] = "c5a9e3d7b1f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("artist_applications", sa.Column("phone", sa.Text(), nullable=True))
    op.add_column("artist_applications", sa.Column("contact_email", sa.Text(), nullable=True))
    op.alter_column("artist_applications", "location", existing_type=sa.Text(), nullable=True)
    op.alter_column("artist_applications", "primary_medium", existing_type=sa.Text(), nullable=True)


def downgrade() -> None:
    op.execute("UPDATE artist_applications SET location = '' WHERE location IS NULL")
    op.execute("UPDATE artist_applications SET primary_medium = '' WHERE primary_medium IS NULL")
    op.alter_column("artist_applications", "primary_medium", existing_type=sa.Text(), nullable=False)
    op.alter_column("artist_applications", "location", existing_type=sa.Text(), nullable=False)
    op.drop_column("artist_applications", "contact_email")
    op.drop_column("artist_applications", "phone")
