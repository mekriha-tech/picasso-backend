from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.api.v1.admin_images import to_http_error
from app.db.session import get_db
from app.models.user import User
from app.schemas.artist_application import (
    ArtistApplicationIn, ArtistApplicationOut, ApplicationWorkIn, ApplicationWorkOut,
    LicenceAcceptanceIn,
)
from app.services import artist_applications as applications_service
from app.services import image_processing
from app.services.artist_applications import ApplicationNotEditableError
from app.services.storage import (
    ImageStorage,
    StorageError,
    StorageNotConfiguredError,
    get_image_storage,
)

router = APIRouter()


def _to_out(application, works) -> dict:
    return {
        "id": application.id,
        "status": application.status,
        "full_name": application.full_name,
        "phone": application.phone,
        "contact_email": application.contact_email,
        "location": application.location,
        "primary_medium": application.primary_medium,
        "years_practising": application.years_practising,
        "website_url": application.website_url,
        "instagram": application.instagram,
        "statement": application.statement,
        "submitted_at": application.submitted_at,
        "reviewed_at": application.reviewed_at,
        "rejection_reason": application.rejection_reason,
        "licence_accepted_at": application.licence_accepted_at,
        "licence_terms_version": application.licence_terms_version,
        "works": [_work_out(w) for w in works],
    }


def _work_out(w) -> dict:
    return {
        "slot_index": w.slot_index,
        "title": w.title,
        "year": w.year,
        "medium": w.medium,
        "dimensions": w.dimensions,
        "image_url": w.image_url,
        "preview_url": w.preview_url,
    }


async def _get_own_open_application_or_404(db, current_user):
    application = await applications_service.get_open_application(db, current_user.id)
    if application is None:
        raise HTTPException(status_code=404, detail="No application yet")
    return application


@router.get("/me/artist-application", response_model=ArtistApplicationOut)
async def get_my_application(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    application = await _get_own_open_application_or_404(db, current_user)
    works = await applications_service.get_application_works(db, application.id)
    return _to_out(application, works)


@router.post("/me/artist-application", response_model=ArtistApplicationOut)
async def upsert_my_application(
    payload: ArtistApplicationIn,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        application = await applications_service.create_or_update_draft(db, current_user.id, payload)
    except ApplicationNotEditableError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    works = await applications_service.get_application_works(db, application.id)
    return _to_out(application, works)


@router.put("/me/artist-application/works/{slot}", response_model=ApplicationWorkOut)
async def set_my_application_work(
    slot: int,
    payload: ApplicationWorkIn,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    if slot not in range(applications_service.MAX_APPLICATION_WORKS):
        raise HTTPException(status_code=422, detail="slot must be 0 or 1")
    application = await _get_own_open_application_or_404(db, current_user)
    try:
        work = await applications_service.set_application_work(db, application, slot, payload, storage)
    except ApplicationNotEditableError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except applications_service.ApplicationWorkValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return _work_out(work)


@router.delete("/me/artist-application/works/{slot}", status_code=204)
async def clear_my_application_work(
    slot: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    # Delete still accepts the legacy third slot so an old three-work draft can be trimmed.
    if slot not in range(applications_service.LEGACY_WORK_SLOTS):
        raise HTTPException(status_code=422, detail="slot must be 0, 1 or 2")
    application = await _get_own_open_application_or_404(db, current_user)
    try:
        await applications_service.clear_application_work(db, application, slot, storage)
    except ApplicationNotEditableError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.post("/me/artist-application/works/{slot}/image", response_model=ApplicationWorkOut)
async def upload_my_application_work_image(
    slot: int,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    if slot not in range(applications_service.MAX_APPLICATION_WORKS):
        raise HTTPException(status_code=422, detail="slot must be 0 or 1")
    application = await _get_own_open_application_or_404(db, current_user)
    if application.status.value != "draft":  # fail before reading the body
        raise HTTPException(status_code=409, detail=applications_service.NOT_EDITABLE)
    # One byte past the limit is enough to reject an oversized upload without buffering all of it.
    # The filename and declared content type are deliberately ignored.
    data = await file.read(image_processing.MAX_UPLOAD_BYTES + 1)
    try:
        work = await applications_service.upload_application_work_image(db, storage, application, slot, data)
    except ApplicationNotEditableError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except applications_service.ApplicationNameRequiredError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except (
        image_processing.InvalidImageError,
        image_processing.ImageTooLargeError,
        StorageNotConfiguredError,
        StorageError,
    ) as exc:
        raise to_http_error(exc)
    return _work_out(work)


@router.delete("/me/artist-application/works/{slot}/image", status_code=204)
async def delete_my_application_work_image(
    slot: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    """Removes the slot's photo. An image is required for a slot, so this clears the whole slot
    (title and details too), exactly like DELETE on the slot itself."""
    if slot not in range(applications_service.LEGACY_WORK_SLOTS):
        raise HTTPException(status_code=422, detail="slot must be 0, 1 or 2")
    application = await _get_own_open_application_or_404(db, current_user)
    try:
        await applications_service.clear_application_work(db, application, slot, storage)
    except ApplicationNotEditableError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return Response(status_code=204)


@router.post("/me/artist-application/submit", response_model=ArtistApplicationOut)
async def submit_my_application(
    payload: LicenceAcceptanceIn | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    application = await _get_own_open_application_or_404(db, current_user)
    try:
        application = await applications_service.submit_application(
            db, application, bool(payload and payload.licence_accepted)
        )
    except ApplicationNotEditableError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except applications_service.ApplicationValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors)
    works = await applications_service.get_application_works(db, application.id)
    return _to_out(application, works)
