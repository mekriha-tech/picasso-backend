import enum
import uuid
from datetime import datetime
from sqlalchemy import (
    Text, SmallInteger, Integer, Numeric, Boolean, DateTime, ForeignKey,
    Enum as SQLEnum, CheckConstraint, func, text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from app.db.session import Base


class ListingType(str, enum.Enum):
    sale = "sale"
    auction = "auction"
    display = "display"


class ArtworkStatus(str, enum.Enum):
    draft = "draft"
    pending_review = "pending_review"
    published = "published"
    reserved = "reserved"
    sold = "sold"
    unlisted = "unlisted"
    removed = "removed"


# What a work depicts (issue #126): a fixed list, in the order filters show it. Value = label.
# Adding one means a migration for the CHECK constraint below.
ARTWORK_SUBJECTS = (
    "Landscape", "Nature", "Portrait", "Figurative", "Abstract", "Still life", "Cityscape",
    "Spiritual", "Other",
)


class Artwork(Base):
    __tablename__ = "artworks"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    artist_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("artist_profiles.id", ondelete="RESTRICT"), nullable=False
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    slug: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    year: Mapped[int | None] = mapped_column(SmallInteger)
    medium: Mapped[str | None] = mapped_column(Text)
    dimensions: Mapped[str | None] = mapped_column(Text)
    width_cm: Mapped[float | None] = mapped_column(Numeric(8, 2))
    height_cm: Mapped[float | None] = mapped_column(Numeric(8, 2))
    category: Mapped[str | None] = mapped_column(Text)
    subject: Mapped[str | None] = mapped_column(Text)  # one of ARTWORK_SUBJECTS
    # The artist's own name for a set of works; one spelling per artist (see services.series).
    series: Mapped[str | None] = mapped_column(Text)
    listing_type: Mapped[ListingType] = mapped_column(
        SQLEnum(ListingType, name="listing_type"),
        default=ListingType.display,
        server_default="display",
        nullable=False,
    )
    status: Mapped[ArtworkStatus] = mapped_column(
        SQLEnum(ArtworkStatus, name="artwork_status"),
        default=ArtworkStatus.draft,
        server_default="draft",
        nullable=False,
    )
    price: Mapped[float | None] = mapped_column(Numeric(12, 2))
    sold: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    sold_price: Mapped[float | None] = mapped_column(Numeric(12, 2))
    sold_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The listing a sale replaced (rule 20), so that undoing a mistaken sale can put it back.
    # Never in API responses.
    listing_type_before_sale: Mapped[ListingType | None] = mapped_column(
        SQLEnum(ListingType, name="listing_type")
    )
    price_before_sale: Mapped[float | None] = mapped_column(Numeric(12, 2))
    primary_image_url: Mapped[str | None] = mapped_column(Text)
    # Name of the uploaded photo for bulk-added drafts, used only to match CSV rows to drafts.
    # Admin-only: never a storage key, never in public responses.
    original_filename: Mapped[str | None] = mapped_column(Text)
    # What the admin asked the artist to change. Only ever set on a draft that was sent back.
    review_note: Mapped[str | None] = mapped_column(Text)
    # When it last entered the review queue; NULL unless pending_review.
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Admin-set display order (issue #114): higher shows earlier, negative goes last, 0 is normal.
    # Only applies to the newest-first order, never to price sorts.
    display_priority: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default="0"
    )
    view_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "subject IN (" + ", ".join(f"'{s}'" for s in ARTWORK_SUBJECTS) + ")",
            name="artworks_subject_values",
        ),
        CheckConstraint("listing_type <> 'sale' OR price IS NOT NULL", name="sale_needs_price"),
        CheckConstraint("listing_type <> 'display' OR price IS NULL", name="display_has_no_price"),
        CheckConstraint(
            "display_priority BETWEEN -100 AND 100", name="artworks_display_priority_range"
        ),
    )
