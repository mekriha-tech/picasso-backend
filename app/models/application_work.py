import uuid
from datetime import datetime
from sqlalchemy import DateTime, Text, SmallInteger, Integer, ForeignKey, CheckConstraint, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from app.db.session import Base


class ApplicationWork(Base):
    __tablename__ = "application_works"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    application_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("artist_applications.id", ondelete="CASCADE"), nullable=False
    )
    slot_index: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    year: Mapped[int | None] = mapped_column(SmallInteger)
    medium: Mapped[str | None] = mapped_column(Text)
    dimensions: Mapped[str | None] = mapped_column(Text)
    image_url: Mapped[str] = mapped_column(Text, nullable=False)
    # Set only for photos uploaded to our storage (same meaning as on artwork_images); NULL for an
    # external image_url link.
    preview_url: Mapped[str | None] = mapped_column(Text)
    storage_provider: Mapped[str | None] = mapped_column(Text)
    storage_key: Mapped[str | None] = mapped_column(Text)
    preview_storage_key: Mapped[str | None] = mapped_column(Text)

    # Set when the uploaded photo was watermarked (see artwork_images.protected_at).
    protected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Private copy of the uploaded file (app/services/originals.py). Never put these in a public
    # or artist schema. NULL = not stored (external URL, or uploaded before issue #120).
    original_storage_provider: Mapped[str | None] = mapped_column(Text)
    original_storage_key: Mapped[str | None] = mapped_column(Text)
    original_width_px: Mapped[int | None] = mapped_column(Integer)
    original_height_px: Mapped[int | None] = mapped_column(Integer)
    original_size_bytes: Mapped[int | None] = mapped_column(Integer)
    original_compressed_from_bytes: Mapped[int | None] = mapped_column(Integer)

    __table_args__ = (
        CheckConstraint("slot_index BETWEEN 0 AND 2", name="application_works_slot_index_check"),
        UniqueConstraint("application_id", "slot_index", name="uq_application_works_slot"),
    )
