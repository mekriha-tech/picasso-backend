"""apply PRD rule 20 to sold artworks, and remember the listing a sale replaced (issue #63)

Until now marking a work sold changed only its status, so it stayed listed for sale with a price.
`sold_at` for those rows is their last update, the best record there is.

Downgrading puts the recorded listing and price back but keeps `sold`, `sold_price` and `sold_at`,
so nothing is lost and upgrading again gives the same result.

Revision ID: b4e8f1a6c2d7
Revises: a7d3c9e5b1f4
Create Date: 2026-12-08 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'b4e8f1a6c2d7'
down_revision: Union[str, Sequence[str], None] = 'a7d3c9e5b1f4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# Run in this order; each is safe to repeat.
BACKFILL_SQL = (
    # Record the sale on every row that is sold by either marker.
    "UPDATE artworks SET sold = true, sold_price = COALESCE(sold_price, price), "
    "sold_at = COALESCE(sold_at, updated_at) WHERE status = 'sold' OR sold",
    # Flagged sold but still shown as available. Hidden rows keep their status, so that nothing
    # private becomes public.
    "UPDATE artworks SET status = 'sold' WHERE sold AND status IN ('published', 'reserved')",
    # Take it off sale, remembering what it was listed as.
    "UPDATE artworks SET listing_type_before_sale = listing_type, price_before_sale = price, "
    "listing_type = 'display', price = NULL "
    "WHERE sold AND (listing_type <> 'display' OR price IS NOT NULL)",
)

RESTORE_SQL = (
    "UPDATE artworks SET listing_type = listing_type_before_sale, price = price_before_sale "
    "WHERE listing_type_before_sale IS NOT NULL"
)


def upgrade() -> None:
    # The enum type already exists (created with the artworks table).
    listing_type = postgresql.ENUM(
        'sale', 'auction', 'display', name='listing_type', create_type=False
    )
    op.add_column('artworks', sa.Column('listing_type_before_sale', listing_type, nullable=True))
    op.add_column('artworks', sa.Column('price_before_sale', sa.Numeric(12, 2), nullable=True))
    for statement in BACKFILL_SQL:
        op.execute(statement)


def downgrade() -> None:
    op.execute(RESTORE_SQL)
    op.drop_column('artworks', 'price_before_sale')
    op.drop_column('artworks', 'listing_type_before_sale')
