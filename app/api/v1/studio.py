"""Artist Studio routes (PRD 4.7). Thin: auth gate, service call, error mapping."""
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApprovedArtist, require_approved_artist
from app.api.v1.admin_images import STORAGE_NOT_CONFIGURED, to_http_error
from app.db.session import get_db
from app.models.artwork import ListingType
from app.schemas.artist_application import LicenceAcceptanceIn
from app.schemas.artwork import ArtworkImageOut, ImageOrderUpdate
from app.schemas.studio import (
    StudioArtworkOut,
    StudioArtworkPage,
    StudioArtworkWrite,
    StudioOverviewOut,
    StudioSeriesOut,
    StudioUploadOut,
)
from app.services import artwork_admin, image_processing
from app.services import artwork_images as images_service
from app.services import artworks as artworks_service
from app.services import series as series_service
from app.services import studio_artworks as studio
from app.services.storage import (
    ImageStorage,
    StorageError,
    StorageNotConfiguredError,
    get_image_storage,
)

router = APIRouter()

_ERRORS = (
    images_service.ArtworkNotFoundError,
    images_service.ImageNotFoundError,
    images_service.ArtworkRemovedError,
    images_service.ArtworkLockedError,
    images_service.ImageLimitReachedError,
    images_service.LastImageError,
    images_service.InvalidOrderError,
    image_processing.InvalidImageError,
    image_processing.ImageTooLargeError,
    StorageNotConfiguredError,
    StorageError,
    studio.ArtworkConflictError,
    artwork_admin.ArtworkValidationError,
    artworks_service.ArtworkNotPublishableError,
)


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, artwork_admin.ArtworkValidationError):
        return HTTPException(422, detail={field: [msg] for field, msg in exc.errors.items()})
    if isinstance(
        exc,
        (
            images_service.ArtworkRemovedError,
            images_service.ArtworkLockedError,
            studio.ArtworkConflictError,
            artworks_service.ArtworkNotPublishableError,
        ),
    ):
        return HTTPException(409, detail=str(exc))
    return to_http_error(exc)  # the image errors, mapped exactly as for the admin API


@router.get("/studio/overview", response_model=StudioOverviewOut)
async def studio_overview(
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
):
    return await studio.overview(db, artist.profile.id)


@router.get("/studio/series", response_model=StudioSeriesOut)
async def list_my_series(
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
):
    return {"items": await series_service.artist_series(db, artist.profile.id)}


@router.get("/studio/artworks", response_model=StudioArtworkPage)
async def list_my_artworks(
    listing_type: ListingType | None = Query(default=None),
    limit: int = Query(default=24, ge=1, le=100),
    cursor: str | None = Query(default=None),
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
):
    try:
        items, next_cursor = await studio.list_own_artworks(
            db, artist.profile.id, listing_type=listing_type, limit=limit, cursor=cursor
        )
    except studio.InvalidCursorError:
        raise HTTPException(status_code=400, detail="Invalid cursor")
    return {"items": items, "next_cursor": next_cursor}


@router.post("/studio/artworks", response_model=StudioArtworkOut, status_code=201)
async def create_my_artwork(
    payload: StudioArtworkWrite,
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
):
    try:
        artwork = await studio.create_own_artwork(
            db, artist.profile.id, payload.model_dump(exclude_unset=True)
        )
    except _ERRORS as exc:
        raise _http_error(exc)
    return await studio.detail_view(db, artwork)


@router.get("/studio/artworks/{artwork_id}", response_model=StudioArtworkOut)
async def get_my_artwork(
    artwork_id: uuid.UUID,
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
):
    try:
        artwork = await studio.get_own_artwork(db, artist.profile.id, artwork_id)
    except _ERRORS as exc:
        raise _http_error(exc)
    return await studio.detail_view(db, artwork)


@router.patch("/studio/artworks/{artwork_id}", response_model=StudioArtworkOut)
async def update_my_artwork(
    artwork_id: uuid.UUID,
    payload: StudioArtworkWrite,
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
):
    try:
        artwork = await studio.update_own_artwork(
            db, artist.profile.id, artwork_id, payload.model_dump(exclude_unset=True)
        )
    except _ERRORS as exc:
        raise _http_error(exc)
    return await studio.detail_view(db, artwork)


@router.delete("/studio/artworks/{artwork_id}", status_code=204)
async def delete_my_artwork(
    artwork_id: uuid.UUID,
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    try:
        await studio.delete_own_artwork(db, artist.profile.id, artwork_id, storage)
    except _ERRORS as exc:
        raise _http_error(exc)
    return Response(status_code=204)


@router.post("/studio/artworks/{artwork_id}/submit", response_model=StudioArtworkOut)
async def submit_my_artwork(
    artwork_id: uuid.UUID,
    payload: LicenceAcceptanceIn | None = None,
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
):
    """Send a draft to the admin review queue. Optional body `{"licence_accepted": true}`."""
    try:
        artwork = await studio.submit_own_artwork(
            db, artist.profile.id, artwork_id, bool(payload and payload.licence_accepted)
        )
    except _ERRORS as exc:
        raise _http_error(exc)
    return await studio.detail_view(db, artwork)


@router.post("/studio/artworks/{artwork_id}/withdraw", response_model=StudioArtworkOut)
async def withdraw_my_artwork(
    artwork_id: uuid.UUID,
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
):
    """Take a work back out of the review queue, as a draft."""
    try:
        artwork = await studio.withdraw_own_artwork(db, artist.profile.id, artwork_id)
    except _ERRORS as exc:
        raise _http_error(exc)
    return await studio.detail_view(db, artwork)


@router.post("/studio/artworks/{artwork_id}/publish", response_model=StudioArtworkOut)
async def publish_my_artwork(
    artwork_id: uuid.UUID,
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
):
    try:
        artwork = await studio.publish_own_artwork(db, artist.profile.id, artwork_id)
    except _ERRORS as exc:
        raise _http_error(exc)
    return await studio.detail_view(db, artwork)


@router.post("/studio/artworks/{artwork_id}/unlist", response_model=StudioArtworkOut)
async def unlist_my_artwork(
    artwork_id: uuid.UUID,
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
):
    try:
        artwork = await studio.unlist_own_artwork(db, artist.profile.id, artwork_id)
    except _ERRORS as exc:
        raise _http_error(exc)
    return await studio.detail_view(db, artwork)


@router.get("/studio/artworks/{artwork_id}/images", response_model=list[ArtworkImageOut])
async def list_my_artwork_images(
    artwork_id: uuid.UUID,
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
):
    try:
        await studio.get_own_artwork(db, artist.profile.id, artwork_id)
    except _ERRORS as exc:
        raise _http_error(exc)
    return await images_service.list_images(db, artwork_id)


@router.post(
    "/studio/artworks/{artwork_id}/images", response_model=StudioUploadOut, status_code=201
)
async def upload_my_artwork_images(
    artwork_id: uuid.UUID,
    files: list[UploadFile] = File(...),
    alt_text: str | None = Form(default=None),
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    # Read now: a rollback inside the loop expires the ORM objects.
    owner_id = artist.profile.id
    try:
        await studio.get_own_artwork(db, owner_id, artwork_id)  # 404 before doing any work
    except _ERRORS as exc:
        raise _http_error(exc)
    if not storage.configured:
        raise HTTPException(status_code=503, detail=STORAGE_NOT_CONFIGURED)
    limit = images_service.MAX_IMAGES_PER_ARTWORK
    if len(files) > limit:
        raise HTTPException(status_code=422, detail=f"Upload at most {limit} images at a time.")

    uploaded: list[ArtworkImageOut] = []
    failed: list[dict] = []
    for index, upload in enumerate(files):
        # One byte past the limit is enough to reject an oversized upload without buffering it
        # all. The filename and declared content type are never trusted.
        data = await upload.read(image_processing.MAX_UPLOAD_BYTES + 1)
        try:
            image = await images_service.add_image(
                db, storage, artwork_id, data, alt_text, owner_id=owner_id
            )
        except _ERRORS as exc:
            error = _http_error(exc)
            failed.append(
                {
                    "index": index,
                    "filename": upload.filename,
                    "status": error.status_code,
                    "detail": error.detail,
                }
            )
            continue
        # Serialise immediately, before a later file's rollback can expire the object.
        uploaded.append(ArtworkImageOut.model_validate(image))

    if not uploaded:  # nothing stored: answer with the first file's error
        raise HTTPException(status_code=failed[0]["status"], detail=failed[0]["detail"])
    return {"uploaded": uploaded, "failed": failed}


@router.put("/studio/artworks/{artwork_id}/images/order", response_model=list[ArtworkImageOut])
async def reorder_my_artwork_images(
    artwork_id: uuid.UUID,
    payload: ImageOrderUpdate,
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await images_service.reorder_images(
            db, artwork_id, payload.image_ids, owner_id=artist.profile.id
        )
    except _ERRORS as exc:
        raise _http_error(exc)


@router.post(
    "/studio/artworks/{artwork_id}/images/{image_id}/primary",
    response_model=list[ArtworkImageOut],
)
async def set_my_primary_image(
    artwork_id: uuid.UUID,
    image_id: uuid.UUID,
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await images_service.set_primary(
            db, artwork_id, image_id, owner_id=artist.profile.id
        )
    except _ERRORS as exc:
        raise _http_error(exc)


@router.delete("/studio/artworks/{artwork_id}/images/{image_id}", status_code=204)
async def delete_my_artwork_image(
    artwork_id: uuid.UUID,
    image_id: uuid.UUID,
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    try:
        await images_service.delete_image(
            db, storage, artwork_id, image_id, owner_id=artist.profile.id
        )
    except _ERRORS as exc:
        raise _http_error(exc)
    return Response(status_code=204)
