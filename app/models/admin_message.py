"""A message an admin sent from the panel (issue #100): the send history.

`id` is the send token minted by the preview page, so the primary key is what stops a double
submit or a refresh from sending the same message twice. Rows are written only by
`app.services.admin_messages.send`, together with the recipients' notifications."""
import uuid
from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base

AUDIENCES = ("everyone", "artists", "collectors", "selected")


class AdminMessage(Base):
    __tablename__ = "admin_messages"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    # SET NULL plus the copied email keep the history readable if the account is ever removed.
    sender_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    sender_email: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    link_url: Mapped[str | None] = mapped_column(Text)
    audience: Mapped[str] = mapped_column(Text, nullable=False)
    recipient_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc), server_default=func.now(),
    )

    __table_args__ = (
        CheckConstraint("length(title) BETWEEN 1 AND 100", name="admin_messages_title_length"),
        CheckConstraint("length(body) BETWEEN 1 AND 500", name="admin_messages_body_length"),
        CheckConstraint(
            "audience IN ('everyone','artists','collectors','selected')",
            name="admin_messages_audience",
        ),
        CheckConstraint("recipient_count > 0", name="admin_messages_recipient_count"),
        Index("admin_messages_recent", created_at.desc(), id.desc()),
    )
