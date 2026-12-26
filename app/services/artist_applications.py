import asyncio
import logging
import secrets
import uuid
from datetime import datetime, timezone
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import func

from app.models.artist_application import ArtistApplication, ApplicationStatus
from app.models.application_work import ApplicationWork
from app.models.user import User, ArtistStatus
from app.schemas.artist_application import ArtistApplicationIn, ApplicationWorkIn
from app.services.cooldowns import is_in_reapply_cooldown, reapply_available_at
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork, ListingType, ArtworkStatus
from app.models.artwork_image import ArtworkImage
from app.services import fingerprints, image_processing, licence, originals
from app.services import notifications as notifications_service
from app.services.slugs import generate_unique_slug
from app.services.storage import (
    ImageStorage,
    StorageNotConfiguredError,
    StorageTooLargeError,
    storage_delete,
    storage_delete_private,
    storage_for_provider,
    storage_put,
)

logger = logging.getLogger(__name__)


# A collector can attach up to this many sample works (0 is fine). The DB slot CHECK still allows
# slot 0-2 so applications filed under the old three-work rule remain valid rows.
MAX_APPLICATION_WORKS = 2
LEGACY_WORK_SLOTS = 3

# artist_profiles.primary_medium is NOT NULL and the admin cannot yet edit a profile, so an
# application filed without a medium gets this neutral default at approval.
DEFAULT_PRIMARY_MEDIUM = "Mixed media"


NAME_FIRST = "Add your name before uploading photos, so your name can be on the watermark."


class ApplicationNameRequiredError(Exception):
    pass


class ApplicationNotEditableError(Exception):
    """Raised when trying to change an application that's no longer a draft, or no longer
    submitted/under_review (see Task 9's use of this for approve/reject/claim)."""


async def get_open_application(db: AsyncSession, user_id: uuid.UUID) -> ArtistApplication | None:
    result = await db.execute(
        select(ArtistApplication)
        .where(ArtistApplication.user_id == user_id)
        .where(ArtistApplication.status.in_([
            ApplicationStatus.draft, ApplicationStatus.submitted, ApplicationStatus.under_review,
        ]))
    )
    return result.scalars().first()


async def get_application_by_id(db: AsyncSession, application_id: uuid.UUID) -> ArtistApplication | None:
    result = await db.execute(select(ArtistApplication).where(ArtistApplication.id == application_id))
    return result.scalars().first()


async def get_application_works(db: AsyncSession, application_id: uuid.UUID) -> list[ApplicationWork]:
    result = await db.execute(
        select(ApplicationWork)
        .where(ApplicationWork.application_id == application_id)
        .order_by(ApplicationWork.slot_index)
    )
    return list(result.scalars().all())


async def create_or_update_draft(
    db: AsyncSession, user_id: uuid.UUID, data: ArtistApplicationIn
) -> ArtistApplication:
    application = await get_open_application(db, user_id)
    if application is not None and application.status != ApplicationStatus.draft:
        raise ApplicationNotEditableError("Cannot edit an application after it's been submitted.")

    if application is None:
        application = ArtistApplication(user_id=user_id)
        db.add(application)

    if data.contact_email is not None:
        contact_email = data.contact_email
    else:
        contact_email = (await db.execute(select(User.email).where(User.id == user_id))).scalar_one_or_none()

    application.full_name = data.full_name
    application.phone = data.phone
    application.contact_email = contact_email
    application.location = data.location
    application.primary_medium = data.primary_medium
    application.years_practising = data.years_practising
    application.website_url = data.website_url
    application.instagram = data.instagram
    application.statement = data.statement

    await db.commit()
    await db.refresh(application)
    return application


NOT_EDITABLE = "Cannot edit an application after it's been submitted."
IMAGE_REQUIRED = "Add a photo or an image_url for this work."


def _stored_files(work: ApplicationWork) -> list[tuple[str, str, str | None]]:
    """(provider, key, url) of the objects an uploaded work holds; url None marks the private
    original. Empty for an external link. Read this BEFORE committing: a commit expires the row."""
    private = []
    if work.original_storage_key:
        private.append((work.original_storage_provider, work.original_storage_key, None))
    if not work.storage_provider:
        return private
    return private + [
        (work.storage_provider, key, url)
        for key, url in ((work.storage_key, work.image_url), (work.preview_storage_key, work.preview_url))
        if key
    ]


def _clear_stored_fields(work: ApplicationWork) -> None:
    work.preview_url = None
    work.storage_provider = None
    work.storage_key = None
    work.preview_storage_key = None
    work.protected_at = None
    originals.clear(work)


async def _file_still_referenced(db: AsyncSession, key: str) -> bool:
    in_images = await db.execute(
        select(ArtworkImage.id)
        .where(or_(
            ArtworkImage.storage_key == key, ArtworkImage.preview_storage_key == key,
            ArtworkImage.original_storage_key == key,
        ))
        .limit(1)
    )
    if in_images.first() is not None:
        return True
    in_works = await db.execute(
        select(ApplicationWork.id)
        .where(or_(
            ApplicationWork.storage_key == key, ApplicationWork.preview_storage_key == key,
            ApplicationWork.original_storage_key == key,
        ))
        .limit(1)
    )
    return in_works.first() is not None


async def cleanup_stored_files(
    db: AsyncSession,
    files: list[tuple[str, str, str | None]],
    storage: ImageStorage | None,
    resolve_storage=storage_for_provider,
) -> None:
    """Best-effort removal of objects an application work no longer uses. Call AFTER the change
    that dropped the reference has been committed. Never raises, and never deletes an object that
    any artwork image or application work still points at, or one that is not ours."""
    for provider, key, url in files:
        try:
            if await _file_still_referenced(db, key):
                continue
            if url is None:  # a private original: its own settings, not the display ones
                owner = originals.owner_of(provider, storage)
                if owner.owns_private(key):
                    await storage_delete_private(owner, key)
                continue
            owner = storage if storage is not None and storage.provider == provider else resolve_storage(provider)
            if owner.owns(key, url):
                await storage_delete(owner, key)
        except Exception:
            logger.warning("Could not clean up application photo %s", key)


async def _get_work(db: AsyncSession, application_id: uuid.UUID, slot_index: int) -> ApplicationWork | None:
    result = await db.execute(
        select(ApplicationWork)
        .where(ApplicationWork.application_id == application_id)
        .where(ApplicationWork.slot_index == slot_index)
    )
    return result.scalars().first()


async def set_application_work(
    db: AsyncSession,
    application: ArtistApplication,
    slot_index: int,
    data: ApplicationWorkIn,
    storage: ImageStorage | None = None,
) -> ApplicationWork:
    if application.status != ApplicationStatus.draft:
        raise ApplicationNotEditableError(NOT_EDITABLE)

    work = await _get_work(db, application.id, slot_index)
    dropped: list[tuple[str, str, str | None]] = []
    if data.image_url is None:
        if work is None or not work.image_url:
            raise ApplicationWorkValidationError(IMAGE_REQUIRED)
    elif work is None:
        work = ApplicationWork(application_id=application.id, slot_index=slot_index)
        db.add(work)
        work.image_url = data.image_url
    elif data.image_url != work.image_url:
        # Pointing the slot at a different image: an uploaded photo it held is no longer used.
        dropped = _stored_files(work)
        _clear_stored_fields(work)
        work.image_url = data.image_url

    work.title = data.title
    work.year = data.year
    work.medium = data.medium
    work.dimensions = data.dimensions

    await db.commit()
    await db.refresh(work)
    await cleanup_stored_files(db, dropped, storage)
    return work


async def upload_application_work_image(
    db: AsyncSession,
    storage: ImageStorage,
    application: ArtistApplication,
    slot_index: int,
    data: bytes,
) -> ApplicationWork:
    """Stores an uploaded photo in the slot (creating a title-less slot if there is none yet; the
    applicant fills the title with PUT). Replaces and cleans up any earlier photo."""
    if application.status != ApplicationStatus.draft:
        raise ApplicationNotEditableError(NOT_EDITABLE)
    if not storage.configured:
        raise StorageNotConfiguredError("Image storage is not configured.")
    # The photo is watermarked with the applicant's name and never re-marked, so the name must
    # exist first (otherwise it would read "(c) Artist").
    if not (application.full_name or "").strip():
        raise ApplicationNameRequiredError(NAME_FIRST)

    application_id = application.id
    vault = originals.destination(storage)  # where the original goes
    # Validate, decode and re-encode before taking any lock. Raises InvalidImageError /
    # ImageTooLargeError with the existing copy.
    processed = await asyncio.to_thread(
        image_processing.process_image, data, application.full_name.strip()
    )
    original = await asyncio.to_thread(originals.prepare, data, vault.private_max_bytes)

    # Re-read the status under a row lock so a concurrent submit cannot be overtaken.
    locked = (
        await db.execute(
            select(ArtistApplication)
            .where(ArtistApplication.id == application_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()
    if locked is None or locked.status != ApplicationStatus.draft:
        await db.rollback()
        raise ApplicationNotEditableError(NOT_EDITABLE)

    prefix = storage.key_prefix
    full_key = f"{prefix}/artworks/{secrets.token_hex(16)}.webp"
    preview_key = f"{prefix}/artworks/{secrets.token_hex(16)}.webp"
    original_key = originals.new_key(vault, original.ext)
    uploaded: list[str] = []
    try:
        await originals.put(vault, original_key, original)
        full_url = await storage_put(storage, full_key, processed.full, processed.content_type)
        uploaded.append(full_key)
        preview_url = await storage_put(storage, preview_key, processed.preview, processed.content_type)
        uploaded.append(preview_key)

        work = await _get_work(db, application_id, slot_index)
        dropped: list[tuple[str, str, str | None]] = []
        if work is None:
            work = ApplicationWork(id=uuid.uuid4(), application_id=application_id, slot_index=slot_index, title="")
            db.add(work)
        else:
            dropped = _stored_files(work)
        work.image_url = full_url
        work.preview_url = preview_url
        work.storage_provider = storage.provider
        work.storage_key = full_key
        work.preview_storage_key = preview_key
        work.protected_at = datetime.now(timezone.utc)
        originals.record(work, vault, original_key, original)
        fingerprints.add_fingerprints(
            db, mark_id=processed.mark_id, phash=processed.phash, application_work_id=work.id
        )
        await db.commit()
    except Exception as exc:
        await db.rollback()
        for remove, store, key in [(storage_delete_private, vault, original_key)] + [
            (storage_delete, storage, k) for k in uploaded
        ]:  # don't leave orphaned objects behind
            try:
                await remove(store, key)
            except Exception:
                logger.warning("Could not clean up orphaned object %s", key)
        if isinstance(exc, StorageTooLargeError):
            raise image_processing.ImageTooLargeError(str(exc)) from exc
        raise
    await db.refresh(work)
    await cleanup_stored_files(db, dropped, storage)
    return work


async def clear_application_work(
    db: AsyncSession, application: ArtistApplication, slot_index: int, storage: ImageStorage | None = None
) -> None:
    """Removes the whole slot (an image is required, so a slot cannot exist without one) and any
    uploaded photo it held. Idempotent."""
    if application.status != ApplicationStatus.draft:
        raise ApplicationNotEditableError(NOT_EDITABLE)

    work = await _get_work(db, application.id, slot_index)
    if work is not None:
        dropped = _stored_files(work)
        await db.delete(work)
        await db.commit()
        await cleanup_stored_files(db, dropped, storage)


async def delete_application(
    db: AsyncSession, application: ArtistApplication, storage: ImageStorage | None = None
) -> None:
    """Deletes an application with its works and their uploaded photos. Photos already carried
    over to an artwork are kept (cleanup skips anything still referenced)."""
    works = await get_application_works(db, application.id)
    dropped = [f for w in works for f in _stored_files(w)]
    for w in works:
        await db.delete(w)
    await db.delete(application)
    await db.commit()
    await cleanup_stored_files(db, dropped, storage)


class ApplicationWorkValidationError(Exception):
    pass


class ApplicationValidationError(Exception):
    def __init__(self, errors: dict[str, list[str]]):
        self.errors = errors
        super().__init__(str(errors))


async def get_last_rejected_application(db: AsyncSession, user_id: uuid.UUID) -> ArtistApplication | None:
    result = await db.execute(
        select(ArtistApplication)
        .where(ArtistApplication.user_id == user_id)
        .where(ArtistApplication.status == ApplicationStatus.rejected)
        .order_by(ArtistApplication.reviewed_at.desc())
    )
    return result.scalars().first()


async def submit_application(
    db: AsyncSession, application: ArtistApplication, licence_accepted: bool = False
) -> ArtistApplication:
    if application.status != ApplicationStatus.draft:
        raise ApplicationNotEditableError("This application has already been submitted.")

    works = await get_application_works(db, application.id)
    errors: dict[str, list[str]] = {}
    if len(works) > MAX_APPLICATION_WORKS:
        errors["works"] = [f"You can add up to {MAX_APPLICATION_WORKS} works."]
    elif any(not (w.title or "").strip() for w in works):
        errors["works"] = ["Give each work a title."]
    if not application.full_name:
        errors["full_name"] = ["Tell us your name."]
    if not application.phone:
        errors["phone"] = ["Tell us your phone number."]
    if licence.is_missing(application, licence_accepted):
        errors["licence_accepted"] = [licence.LICENCE_REQUIRED_MESSAGE]
    if errors:
        raise ApplicationValidationError(errors)

    result = await db.execute(select(User).where(User.id == application.user_id))
    user = result.scalars().first()
    if user is not None and user.artist_status == ArtistStatus.approved:
        raise ApplicationValidationError(
            {"non_field_errors": ["You're already an approved artist."]}
        )

    last_rejected = await get_last_rejected_application(db, application.user_id)
    if last_rejected is not None and last_rejected.reviewed_at is not None:
        now = datetime.now(timezone.utc)
        if is_in_reapply_cooldown(last_rejected.reviewed_at, now):
            available_at = reapply_available_at(last_rejected.reviewed_at)
            raise ApplicationValidationError(
                {"non_field_errors": [f"You can reapply on {available_at.date().isoformat()}."]}
            )

    licence.apply_acceptance(application, licence_accepted)
    application.status = ApplicationStatus.submitted
    application.submitted_at = func.now()
    user.artist_status = ArtistStatus.pending

    await db.commit()
    await db.refresh(application)
    return application


async def claim_application(db: AsyncSession, application: ArtistApplication, admin: User) -> ArtistApplication:
    if application.status != ApplicationStatus.submitted:
        raise ApplicationNotEditableError("Only a submitted application can be claimed.")
    application.status = ApplicationStatus.under_review
    application.reviewed_by = admin.id
    await db.commit()
    await db.refresh(application)
    return application


async def approve_application(db: AsyncSession, application: ArtistApplication, admin: User) -> ArtistProfile:
    # Locked and re-read, so two clicks decide (and notify) once.
    await db.refresh(application, with_for_update=True)
    if application.status not in (ApplicationStatus.submitted, ApplicationStatus.under_review):
        raise ApplicationNotEditableError("Only a submitted or under-review application can be approved.")

    works = await get_application_works(db, application.id)

    profile_slugs_result = await db.execute(select(ArtistProfile.slug))
    existing_profile_slugs = {row[0] for row in profile_slugs_result.all()}
    profile_slug = generate_unique_slug(application.full_name, existing_profile_slugs)

    profile = ArtistProfile(
        user_id=application.user_id,
        display_name=application.full_name,
        slug=profile_slug,
        primary_medium=application.primary_medium or DEFAULT_PRIMARY_MEDIUM,
        years_practising=application.years_practising,
        statement=application.statement,
        website_url=application.website_url,
        instagram=application.instagram,
        licence_accepted_at=application.licence_accepted_at,
        licence_terms_version=application.licence_terms_version,
    )
    db.add(profile)
    await db.flush()

    artwork_slugs_result = await db.execute(select(Artwork.slug))
    existing_artwork_slugs = {row[0] for row in artwork_slugs_result.all()}

    for work in works:
        title = work.title or "Untitled"
        artwork_slug = generate_unique_slug(title, existing_artwork_slugs)
        existing_artwork_slugs.add(artwork_slug)
        artwork = Artwork(
            artist_id=profile.id,
            title=title,
            slug=artwork_slug,
            year=work.year,
            medium=work.medium,
            dimensions=work.dimensions,
            listing_type=ListingType.display,
            status=ArtworkStatus.draft,
            primary_image_url=work.image_url,
        )
        db.add(artwork)
        await db.flush()
        # An uploaded photo is shared, not copied: the artwork image points at the same objects
        # (and carries their storage keys so the artwork pipeline can delete them later).
        image = ArtworkImage(
            id=uuid.uuid4(),
            artwork_id=artwork.id, url=work.image_url, preview_url=work.preview_url,
            storage_provider=work.storage_provider, storage_key=work.storage_key,
            preview_storage_key=work.preview_storage_key, is_primary=True, sort_order=0,
            protected_at=work.protected_at,
        )
        originals.copy(work, image)
        db.add(image)
        await db.flush()
        await fingerprints.link_application_work(
            db, work.id, artwork_image_id=image.id, artwork_id=artwork.id, artist_profile_id=profile.id
        )

    application.status = ApplicationStatus.approved
    application.reviewed_at = func.now()
    application.reviewed_by = admin.id

    result = await db.execute(select(User).where(User.id == application.user_id))
    user = result.scalars().first()
    user.artist_status = ArtistStatus.approved
    await notifications_service.application_approved(db, application.id, application.user_id)

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ApplicationNotEditableError(
            "This application (or applicant) was already approved."
        )
    await db.refresh(profile)
    return profile


async def reject_application(
    db: AsyncSession, application: ArtistApplication, admin: User, reason: str,
    storage: ImageStorage | None = None,
) -> ArtistApplication:
    await db.refresh(application, with_for_update=True)
    if application.status not in (ApplicationStatus.submitted, ApplicationStatus.under_review):
        raise ApplicationNotEditableError("Only a submitted or under-review application can be rejected.")

    application.status = ApplicationStatus.rejected
    application.reviewed_at = func.now()
    application.reviewed_by = admin.id
    application.rejection_reason = reason

    result = await db.execute(select(User).where(User.id == application.user_id))
    user = result.scalars().first()
    user.artist_status = ArtistStatus.rejected

    # A rejected application's photos are no longer needed: drop the files and blank the dead
    # link (admin pages show "Photo removed"). External links are left as they are.
    dropped: list[tuple[str, str, str | None]] = []
    for work in await get_application_works(db, application.id):
        files = _stored_files(work)
        if files:
            dropped.extend(files)
            _clear_stored_fields(work)
            work.image_url = ""

    await notifications_service.application_rejected(db, application.id, application.user_id, reason)
    await db.commit()
    await db.refresh(application)
    await cleanup_stored_files(db, dropped, storage)
    return application


async def list_applications(
    db: AsyncSession, status: ApplicationStatus | None = None
) -> list[tuple[ArtistApplication, list, str]]:
    query = select(ArtistApplication, User.email).join(User, User.id == ArtistApplication.user_id)
    if status is not None:
        query = query.where(ArtistApplication.status == status)
    query = query.order_by(ArtistApplication.created_at.desc())
    result = await db.execute(query)
    rows = []
    for application, email in result.all():
        works = await get_application_works(db, application.id)
        rows.append((application, works, email))
    return rows


async def count_waiting_applications(db: AsyncSession) -> int:
    """Applications the owner still has to decide on (submitted or under review)."""
    result = await db.execute(
        select(func.count()).select_from(ArtistApplication).where(
            ArtistApplication.status.in_([ApplicationStatus.submitted, ApplicationStatus.under_review])
        )
    )
    return int(result.scalar_one())
