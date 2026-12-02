from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ApprovedArtist, require_approved_artist
from app.api.v1.admin_images import STORAGE_NOT_CONFIGURED, to_http_error
from app.db.session import get_db
from app.schemas.artist_profile import ArtistProfileOut, ArtistProfileUpdate, AvatarOut
from app.services import artist_avatar, image_processing
from app.services import artist_profile as profile_service
from app.services.storage import (
    ImageStorage,
    StorageError,
    StorageNotConfiguredError,
    get_image_storage,
)

router = APIRouter()


@router.get("/me/artist-profile", response_model=ArtistProfileOut)
async def get_my_artist_profile(artist: ApprovedArtist = Depends(require_approved_artist)):
    return profile_service.profile_view(artist.user, artist.profile)


@router.patch("/me/artist-profile", response_model=ArtistProfileOut)
async def update_my_artist_profile(
    payload: ArtistProfileUpdate,
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
):
    try:
        return await profile_service.update_profile(
            db, artist.user, artist.profile, payload.model_dump(exclude_unset=True)
        )
    except profile_service.ProfileValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors)


@router.put("/me/artist-profile/photo", response_model=AvatarOut)
async def replace_my_artist_photo(
    file: UploadFile = File(...),
    artist: ApprovedArtist = Depends(require_approved_artist),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    if not storage.configured:
        raise HTTPException(status_code=503, detail=STORAGE_NOT_CONFIGURED)
    # One byte past the limit is enough to reject an oversized upload without buffering it all.
    data = await file.read(image_processing.MAX_UPLOAD_BYTES + 1)
    try:
        url = await artist_avatar.store_artist_avatar(db, storage, artist.user, data)
    except (
        image_processing.InvalidImageError,
        image_processing.ImageTooLargeError,
        StorageNotConfiguredError,
        StorageError,
    ) as exc:
        raise to_http_error(exc)
    return {"avatar_url": url}
