import uuid
from datetime import datetime
from typing import Literal
from pydantic import BaseModel


class ArtistEmbed(BaseModel):
    slug: str
    display_name: str
    tier: Literal["master", "emerging"]


class ArtworkImageOut(BaseModel):
    url: str
    alt_text: str | None
    sort_order: int
    is_primary: bool


class ArtworkCardOut(BaseModel):
    id: str
    slug: str
    title: str
    artist: ArtistEmbed
    primary_image_url: str | None
    primary_preview_url: str | None
    medium: str | None
    dimensions: str | None
    year: int | None
    listing_type: str
    status: str
    badge: str
    price: str | None
    sold: bool
    sold_price: str | None
    auction: None
    in_wishlist: bool


class ArtworkDetailOut(ArtworkCardOut):
    description: str | None
    width_cm: str | None
    height_cm: str | None
    category: str | None
    subject: str | None
    series: str | None
    # Other works of the same artist's series (at most 12), [] when there is no series.
    series_artworks: list[ArtworkCardOut]
    view_count: int
    images: list[ArtworkImageOut]
    # Only for a signed-in buyer who has a live pending order for this work (false/null otherwise,
    # always for anonymous callers): lets "Buy now" resume instead of showing "Reserved".
    reserved_by_me: bool = False
    pending_order_id: uuid.UUID | None = None


class SubjectCountOut(BaseModel):
    value: str
    count: int


class SubjectCountsOut(BaseModel):
    items: list[SubjectCountOut]


class PaginatedArtworksOut(BaseModel):
    items: list[ArtworkCardOut]
    next_cursor: str | None
    teaser: bool = False


class FeaturedArtworksOut(BaseModel):
    sale: list[ArtworkCardOut]
    auction: list[ArtworkCardOut]
    display: list[ArtworkCardOut]


class ArtistCardOut(BaseModel):
    slug: str
    display_name: str
    tier: Literal["master", "emerging"]
    primary_medium: str
    cover_image_url: str | None
    avatar_url: str | None
    is_featured: bool


class ArtistDetailOut(ArtistCardOut):
    statement: str | None
    years_practising: int | None
    website_url: str | None
    instagram: str | None
    approved_at: datetime
    works: list[ArtworkCardOut]
    teaser: bool = False


class PaginatedArtistsOut(BaseModel):
    items: list[ArtistCardOut]
    next_cursor: str | None
    teaser: bool = False
