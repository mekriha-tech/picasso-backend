"""Artist tiers (issue #104): Master and Emerging.

Effective tier = the admin's `artist_profiles.tier_override` if set, else Master when the artist
has practised for AUTOMATIC_MASTER_YEARS or more, else Emerging (also when years are unknown).
The derived value is never stored: change the years or the override and every surface follows.
`effective_tier` (Python) and `tier_sql` (a SQL expression for filters) are the only two places
the rule is written, and a test pins them to each other.
"""
from sqlalchemy import Text, case, literal_column

from app.models.artist_profile import ArtistProfile

MASTER = "master"
EMERGING = "emerging"
TIERS = (MASTER, EMERGING)
AUTOMATIC_MASTER_YEARS = 15


def effective_tier(years_practising: int | None, tier_override: str | None) -> str:
    if tier_override in TIERS:
        return tier_override
    if years_practising is not None and years_practising >= AUTOMATIC_MASTER_YEARS:
        return MASTER
    return EMERGING


def tier_sql():
    """SQL twin of `effective_tier`, over ArtistProfile columns."""
    return case(
        (ArtistProfile.tier_override.in_(TIERS), ArtistProfile.tier_override),
        (ArtistProfile.years_practising >= AUTOMATIC_MASTER_YEARS, literal_column(f"'{MASTER}'", Text)),
        else_=literal_column(f"'{EMERGING}'", Text),
    )


def validate_tier_override(value: str | None) -> str | None:
    """Form value to column value: blank means Automatic (None). Anything else must be a tier."""
    value = (value or "").strip()
    if not value:
        return None
    if value not in TIERS:
        raise ValueError(value)
    return value
