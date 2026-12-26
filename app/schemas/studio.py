import uuid
from datetime import datetime

from pydantic import BaseModel

from app.schemas.artwork import ArtworkImageOut


class StudioArtworkCard(BaseModel):
    id: uuid.UUID
    title: str
    slug: str
    listing_type: str
    status: str
    primary_image_url: str | None
    primary_preview_url: str | None
    created_at: datetime
    review_note: str | None
    approved: bool


class StudioArtworkOut(StudioArtworkCard):
    """One artwork with its editable fields. Money and centimetres are strings."""

    description: str | None
    year: int | None
    medium: str | None
    dimensions: str | None
    width_cm: str | None
    height_cm: str | None
    category: str | None
    subject: str | None
    series: str | None
    price: str | None
    sold: bool
    updated_at: datetime


class StudioArtworkPage(BaseModel):
    items: list[StudioArtworkCard]
    next_cursor: str | None


class StudioSeriesOut(BaseModel):
    items: list[str]


class StudioStatusCounts(BaseModel):
    draft: int
    pending_review: int
    published: int
    reserved: int
    sold: int
    unlisted: int
    removed: int


class StudioListingTypeCounts(BaseModel):
    sale: int
    auction: int
    display: int


class StudioOverviewOut(BaseModel):
    total: int
    by_status: StudioStatusCounts
    by_listing_type: StudioListingTypeCounts
    recent: list[StudioArtworkCard]
    # Licence statement ("These works are my own and I give Canvico permission to display and
    # promote them."): show the checkbox while `licence_accepted` is false.
    licence_accepted: bool = False
    licence_accepted_at: datetime | None = None
    licence_terms_version: str | None = None
    licence_current_terms_version: str = ""


class StudioArtworkWrite(BaseModel):
    """Body of both create (`title` required) and PATCH (only sent keys change). Unknown keys,
    including `status`, `sold`, `sold_price`, `is_featured` and `artist_id`, are ignored.
    Money and centimetres must be strings; a JSON number is rejected. `listing_type` and `price`
    are set by an admin: only null, `display` or the current value are accepted."""

    title: str | None = None
    description: str | None = None
    year: int | None = None
    medium: str | None = None
    dimensions: str | None = None
    width_cm: str | None = None
    height_cm: str | None = None
    category: str | None = None
    subject: str | None = None
    series: str | None = None
    listing_type: str | None = None
    price: str | None = None


class StudioUploadFailure(BaseModel):
    index: int
    filename: str | None
    status: int
    detail: str


class StudioUploadOut(BaseModel):
    uploaded: list[ArtworkImageOut]
    failed: list[StudioUploadFailure]
