import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base

MARK_ALGORITHM = "mark-v1"  # hash = the 12-hex-character id hidden in the pixels
PHASH_ALGORITHM = "phash64-v1"  # hash = 16 hex characters, perceptual hash of the stored full image
SOURCES = ("upload", "reprocess", "backfill")


class ImageFingerprint(Base):
    """Registry used to prove an image came from Canvico (issue #111). Admin-only data: nothing
    here is ever returned by a public endpoint.

    One row per (image, algorithm, hash). The row outlives the image it describes
    (artwork_image_id becomes NULL when the image is deleted); artwork_id and artist_profile_id
    are plain copies without a foreign key for the same reason, so a takedown can still name the
    artist after the artwork was removed."""

    __tablename__ = "image_fingerprints"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()")
    )
    artwork_image_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("artwork_images.id", ondelete="SET NULL")
    )
    # Photos of a pending artist application have no artwork image yet; approval links them.
    application_work_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("application_works.id", ondelete="SET NULL")
    )
    artwork_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    artist_profile_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    algorithm: Mapped[str] = mapped_column(Text, nullable=False)
    hash: Mapped[str] = mapped_column(Text, nullable=False)
    # upload = computed when the image was first stored; reprocess = when the re-process script
    # rebuilt it; backfill = computed later from a stored file (so created_at is NOT the upload date).
    source: Mapped[str] = mapped_column(Text, nullable=False, default="upload", server_default="upload")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("algorithm IN ('mark-v1', 'phash64-v1')", name="image_fingerprints_algorithm_check"),
        CheckConstraint("source IN ('upload', 'reprocess', 'backfill')", name="image_fingerprints_source_check"),
        CheckConstraint(
            "(algorithm = 'mark-v1' AND length(hash) = 12) OR (algorithm = 'phash64-v1' AND length(hash) = 16)",
            name="image_fingerprints_hash_length_check",
        ),
        UniqueConstraint("artwork_image_id", "algorithm", "hash", name="uq_image_fingerprints_image_algorithm_hash"),
        Index("ix_image_fingerprints_algorithm_hash", "algorithm", "hash"),
        Index("ix_image_fingerprints_artwork_image_id", "artwork_image_id"),
        Index("ix_image_fingerprints_application_work_id", "application_work_id"),
        # A mark id identifies exactly one image.
        Index("uq_image_fingerprints_mark", "hash", unique=True, postgresql_where=text("algorithm = 'mark-v1'")),
    )
