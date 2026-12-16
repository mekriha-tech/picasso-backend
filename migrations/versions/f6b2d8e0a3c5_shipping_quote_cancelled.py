"""shipping_quotes: allow the status 'cancelled' (buyer cancel, issue #102 follow-up)

Only widens the status CHECK. `cancelled` is not an open state, so the partial unique index
`one_open_quote_per_buyer_artwork` (requested, quoted) is untouched and a cancelled quote frees
the buyer's slot. Downgrade turns any cancelled quote into `closed` first.

Revision ID: f6b2d8e0a3c5
Revises: e5a1c7d9b2f4
Create Date: 2026-12-15 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op

revision: str = 'f6b2d8e0a3c5'
down_revision: Union[str, Sequence[str], None] = 'e5a1c7d9b2f4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD = "status IN ('requested','quoted','declined','expired','closed','paid')"
NEW = "status IN ('requested','quoted','declined','expired','closed','paid','cancelled')"


def upgrade() -> None:
    op.drop_constraint('shipping_quote_status', 'shipping_quotes', type_='check')
    op.create_check_constraint('shipping_quote_status', 'shipping_quotes', NEW)


def downgrade() -> None:
    op.execute("UPDATE shipping_quotes SET status = 'closed' WHERE status = 'cancelled'")
    op.drop_constraint('shipping_quote_status', 'shipping_quotes', type_='check')
    op.create_check_constraint('shipping_quote_status', 'shipping_quotes', OLD)
