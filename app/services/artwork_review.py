"""The admin side of artwork approval (issue #59): the review queue, approve, send back.

Approving sets listing type and price and publishes in one transaction, under the artwork's row
lock. Rules 8 and 10 are the same checks every other admin path uses. Each decision writes an
AdminAuditLog row in that transaction.

`seen` identifies the submission the admin was looking at: if the artist withdrew and submitted
again in the meantime (possibly with other photos), the decision is refused.
"""
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin_audit_log import AdminAuditLog
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork, ArtworkStatus
from app.models.artwork_image import ArtworkImage
from app.models.user import User
from app.services import artwork_admin
from app.services import artworks as artworks_service
from app.services.artwork_images import lock_artwork

ACTION_APPROVE = "artwork_approved"
ACTION_SEND_BACK = "artwork_sent_back"
MAX_NOTE_LENGTH = 1000

NOT_PENDING = "This artwork is no longer waiting for review. Nothing was changed."
RESUBMITTED = "The artist submitted this artwork again. Check it and decide again."
NOTE_REQUIRED = "Tell the artist what to change."
NOTE_TOO_LONG = f"The note can be at most {MAX_NOTE_LENGTH} characters."


class ReviewStateError(Exception):
    """The artwork is not (or no longer) in the state the admin acted on."""


def _pending():
    return (Artwork.status == ArtworkStatus.pending_review, Artwork.deleted_at.is_(None))


def submission_token(artwork: Artwork) -> str:
    return artwork.submitted_at.isoformat() if artwork.submitted_at else ""


async def pending_count(db: AsyncSession) -> int:
    return (
        await db.execute(select(func.count()).select_from(Artwork).where(*_pending()))
    ).scalar_one()


async def list_pending(db: AsyncSession) -> list[tuple[Artwork, str, str | None]]:
    """(artwork, artist name, thumbnail URL), longest waiting first."""
    result = await db.execute(
        select(Artwork, ArtistProfile.display_name, ArtworkImage.preview_url)
        .join(ArtistProfile, Artwork.artist_id == ArtistProfile.id)
        .outerjoin(
            ArtworkImage, (ArtworkImage.artwork_id == Artwork.id) & ArtworkImage.is_primary
        )
        .where(*_pending())
        .order_by(Artwork.submitted_at.asc().nullsfirst(), Artwork.id)
    )
    return [(a, name, preview or a.primary_image_url) for a, name, preview in result.all()]


async def _lock_pending(db: AsyncSession, artwork_id: uuid.UUID, seen: str) -> Artwork:
    artwork = await lock_artwork(db, artwork_id)  # raises ArtworkNotFoundError
    message = None
    if artwork.status != ArtworkStatus.pending_review:
        message = NOT_PENDING
    elif seen != submission_token(artwork):
        message = RESUBMITTED
    if message:
        await db.rollback()
        raise ReviewStateError(message)
    return artwork


async def _audit(db: AsyncSession, actor: User, artwork: Artwork, action: str) -> None:
    artist = (
        await db.execute(
            select(User)
            .join(ArtistProfile, ArtistProfile.user_id == User.id)
            .where(ArtistProfile.id == artwork.artist_id)
        )
    ).scalars().one()
    db.add(
        AdminAuditLog(
            actor_id=actor.id, actor_email=str(actor.email), target_user_id=artist.id,
            target_email=str(artist.email), action=action, artwork_id=artwork.id,
        )
    )


async def approve(
    db: AsyncSession, actor: User, artwork_id: uuid.UUID, *, listing_type: str, price: str,
    seen: str,
) -> Artwork:
    """Raises ArtworkNotFoundError, ReviewStateError, ArtworkValidationError (rule 8) or
    ArtworkNotPublishableError (rule 10); nothing is written when it raises."""
    artwork = await _lock_pending(db, artwork_id, seen)
    raw = artwork_admin.form_values(artwork)
    raw.update(listing_type=listing_type, price=price)
    try:
        clean = await artwork_admin.clean_artwork_form(db, raw, existing=artwork)
        await artworks_service.check_publishable(db, artwork)
    except (artwork_admin.ArtworkValidationError, artworks_service.ArtworkNotPublishableError):
        await db.rollback()
        raise
    artwork.listing_type, artwork.price = clean["listing_type"], clean["price"]
    artworks_service.apply_status(artwork, ArtworkStatus.published)
    await _audit(db, actor, artwork, ACTION_APPROVE)
    await db.commit()
    await db.refresh(artwork)
    return artwork


async def send_back(
    db: AsyncSession, actor: User, artwork_id: uuid.UUID, *, note: str, seen: str
) -> Artwork:
    """Back to draft with a note for the artist."""
    note = note.replace("\r\n", "\n").strip()
    if not note:
        raise artwork_admin.ArtworkValidationError({"note": NOTE_REQUIRED})
    if len(note) > MAX_NOTE_LENGTH:
        raise artwork_admin.ArtworkValidationError({"note": NOTE_TOO_LONG})
    artwork = await _lock_pending(db, artwork_id, seen)
    artworks_service.apply_status(artwork, ArtworkStatus.draft)
    artwork.review_note = note
    await _audit(db, actor, artwork, ACTION_SEND_BACK)
    await db.commit()
    await db.refresh(artwork)
    return artwork
