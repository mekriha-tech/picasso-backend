"""An in-app notification (PRD 3.8, issue #88). Rows are created only by
`app.services.notifications.notify`."""
import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Index, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str | None] = mapped_column(Text)
    link_url: Mapped[str | None] = mapped_column(Text)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Names the event that caused the row, so the same event can never notify a user twice.
    dedupe_key: Mapped[str | None] = mapped_column(Text)
    # Set in Python: now() is the transaction's start time on Postgres.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc), server_default=func.now(),
    )

    __table_args__ = (
        # The user's list, newest first, keyset-paginated on (created_at, id).
        Index("notifications_user_recent", "user_id", created_at.desc(), id.desc()),
        Index(
            "notifications_unread_idx", "user_id", created_at.desc(),
            postgresql_where=text("read_at IS NULL"),
        ),
        Index(
            "notifications_dedupe", "user_id", "dedupe_key", unique=True,
            postgresql_where=text("dedupe_key IS NOT NULL"),
        ),
    )
