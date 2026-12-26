import asyncio
import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin_panel.auth import get_session_admin_user
from app.admin_panel.csrf import verify_csrf
from app.admin_panel.templates import templates
from app.db.session import get_db
from app.models.artwork import ARTWORK_SUBJECTS, ArtworkStatus, ListingType
from app.models.artwork_image import ArtworkImage
from app.models.user import User
from app.services import artwork_admin, artwork_review, bulk_artworks
from app.services import artwork_images as images_service
from app.services import artworks as artworks_service
from app.services import image_processing, originals
from app.services import series as series_service
from app.services.storage import (
    ImageStorage,
    StorageError,
    StorageNotConfiguredError,
    get_image_storage,
)

router = APIRouter()

FORM_FIELDS = (
    "artist_id", "title", "year", "medium", "dimensions", "width_cm", "height_cm",
    "category", "subject", "series", "listing_type", "price", "description", "display_priority",
)
LISTING_TYPES = [t.value for t in ListingType]

# Errors from the image service that are shown to the admin as-is.
IMAGE_USER_ERRORS = (
    images_service.ArtworkNotFoundError,
    images_service.ImageNotFoundError,
    images_service.ImageLimitReachedError,
    images_service.LastImageError,
    images_service.InvalidOrderError,
    image_processing.InvalidImageError,
    image_processing.ImageTooLargeError,
    StorageError,
)
AMOUNT_PAID_SOLD_ONLY = (
    "The amount paid applies to sold works only, so nothing was changed. To list a work for "
    "sale, open the artwork, set listing type to sale and enter a price."
)
STORAGE_NOT_CONFIGURED = "Image storage is not configured on this server."


def _redirect(path: str, *, error: str | None = None, notice: str | None = None) -> RedirectResponse:
    params = []
    if error:
        params.append(f"error={quote(error)}")
    if notice:
        params.append(f"notice={quote(notice)}")
    url = path + ("?" + "&".join(params) if params else "")
    return RedirectResponse(url=url, status_code=303)


def _edit_url(artwork_id: uuid.UUID) -> str:
    return f"/admin/artworks/{artwork_id}/edit"


async def _render_form(
    request: Request,
    db: AsyncSession,
    storage: ImageStorage,
    *,
    artwork=None,
    values: dict,
    errors: dict | None = None,
    error: str | None = None,
    notice: str | None = None,
    status_code: int = 200,
):
    images = await images_service.list_images(db, artwork.id) if artwork else []
    listing_types = LISTING_TYPES
    if artwork is None or artwork.listing_type != ListingType.auction:
        # Auction listings need an auction row (PRD rule 8); auctions are not built yet.
        listing_types = [t for t in LISTING_TYPES if t != ListingType.auction.value]
    if artwork is not None and (artwork.sold or artwork.status == ArtworkStatus.sold):
        listing_types = [ListingType.display.value]  # rule 20
    return templates.TemplateResponse(
        request,
        "artwork_form.html",
        {
            "artwork": artwork,
            "values": values,
            "errors": errors or {},
            "error": error,
            "notice": notice,
            "artists": await artwork_admin.list_artist_choices(db),
            "images": images,
            "statuses": [s.value for s in ArtworkStatus],
            "listing_types": listing_types,
            "subjects": ARTWORK_SUBJECTS,
            "series_by_artist": await series_service.all_series(db),
            "storage_configured": storage.configured,
        },
        status_code=status_code,
    )


async def _form_values(request: Request) -> dict:
    form = await request.form()
    return {
        name: str(form.get(name) or "")
        for name in FORM_FIELDS
        # Never reset by a form that doesn't send them.
        if name in form or name not in bulk_artworks.KEEP_IF_NOT_SENT
    }


@router.get("/artworks")
async def artworks_list(
    request: Request,
    status: str | None = None,
    pinned: str | None = None,
    sort: str | None = None,
    error: str | None = None,
    notice: str | None = None,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    pinned_only = pinned == "1"
    by_priority = sort == "priority"
    try:
        rows = await artworks_service.list_artworks(
            db, status=status, pinned_only=pinned_only, by_priority=by_priority
        )
    except Exception:
        await db.rollback()
        rows = await artworks_service.list_artworks(
            db, status=None, pinned_only=pinned_only, by_priority=by_priority
        )
    return templates.TemplateResponse(
        request,
        "artworks_list.html",
        {
            "artworks": rows,
            "pending_count": await artwork_review.pending_count(db),
            "current_status": status,
            "pinned_only": pinned_only,
            "by_priority": by_priority,
            "statuses": [s.value for s in ArtworkStatus],
            "subjects": ARTWORK_SUBJECTS,
            "series_by_artist": await series_service.all_series(db),
            "error": error,
            "notice": notice,
        },
    )


@router.get("/artworks/new")
async def artwork_new_form(
    request: Request,
    artist_id: str = "",
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    values = {name: "" for name in FORM_FIELDS}
    values["listing_type"] = ListingType.display.value
    values["artist_id"] = artist_id  # e.g. linked from the Artists page
    return await _render_form(request, db, storage, values=values)


@router.post("/artworks/new", dependencies=[Depends(verify_csrf)])
async def artwork_create(
    request: Request,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    values = await _form_values(request)
    try:
        artwork = await artwork_admin.create_artwork(db, values)
    except artwork_admin.ArtworkValidationError as exc:
        return await _render_form(
            request, db, storage, values=values, errors=exc.errors, status_code=422
        )
    return _redirect(
        _edit_url(artwork.id), notice="Draft created. Add images below, then publish it."
    )


@router.get("/artworks/{artwork_id}/edit")
async def artwork_edit_form(
    request: Request,
    artwork_id: uuid.UUID,
    error: str | None = None,
    notice: str | None = None,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    artwork = await artworks_service.get_artwork_by_id(db, artwork_id)
    if artwork is None:
        return _redirect("/admin/artworks", error="Artwork not found.")
    return await _render_form(
        request, db, storage, artwork=artwork, values=artwork_admin.form_values(artwork),
        error=error, notice=notice,
    )


@router.post("/artworks/{artwork_id}/edit", dependencies=[Depends(verify_csrf)])
async def artwork_update(
    request: Request,
    artwork_id: uuid.UUID,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    artwork = await artworks_service.get_artwork_by_id(db, artwork_id)
    if artwork is None:
        return _redirect("/admin/artworks", error="Artwork not found.")
    values = await _form_values(request)
    try:
        await artwork_admin.update_artwork(db, artwork, values)
    except artworks_service.ArtworkGoneError:
        return _redirect("/admin/artworks", error="Artwork not found.")
    except artwork_admin.ArtworkValidationError as exc:  # validation runs before any change
        return await _render_form(
            request, db, storage, artwork=artwork, values=values, errors=exc.errors,
            status_code=422,
        )
    return _redirect(_edit_url(artwork_id), notice="Changes saved.")


@router.get("/artworks/{artwork_id}/delete")
async def artwork_delete_confirm(
    request: Request,
    artwork_id: uuid.UUID,
    error: str | None = None,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    artwork = await artworks_service.get_artwork_by_id(db, artwork_id)
    if artwork is None:
        return _redirect("/admin/artworks", error="Artwork not found.")
    artist_name = dict(await artwork_admin.list_artist_choices(db)).get(artwork.artist_id, "")
    return templates.TemplateResponse(
        request,
        "artwork_delete.html",
        {"artwork": artwork, "artist_name": artist_name, "error": error},
    )


@router.post("/artworks/{artwork_id}/delete", dependencies=[Depends(verify_csrf)])
async def artwork_delete(
    artwork_id: uuid.UUID,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    artwork = await artworks_service.get_artwork_by_id(db, artwork_id)
    if artwork is None:
        return _redirect("/admin/artworks", error="Artwork not found.")
    title = artwork.title
    try:
        await artwork_admin.delete_artwork(db, artwork, storage)
    except artworks_service.ArtworkGoneError:
        return _redirect("/admin/artworks", error="Artwork not found.")
    except artwork_admin.ArtworkNotDeletableError as exc:
        return _redirect(f"/admin/artworks/{artwork_id}/delete", error=str(exc))
    return _redirect("/admin/artworks", notice=f"Deleted {title}.")


@router.post("/artworks/{artwork_id}/tags", dependencies=[Depends(verify_csrf)])
async def artwork_tags(
    request: Request,
    artwork_id: uuid.UUID,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Quick tagging from the artworks list: subject and series only."""
    artwork = await artworks_service.get_artwork_by_id(db, artwork_id)
    if artwork is None:
        return _redirect("/admin/artworks", error="Artwork not found.")
    title = artwork.title
    form = await request.form()
    values = {n: str(form.get(n) or "") for n in bulk_artworks.KEEP_IF_NOT_SENT if n in form}
    try:
        await artwork_admin.set_tags(db, artwork, values)
    except artworks_service.ArtworkGoneError:
        return _redirect("/admin/artworks", error="Artwork not found.")
    except artwork_admin.ArtworkValidationError as exc:
        return _redirect("/admin/artworks", error=str(exc))
    return _redirect("/admin/artworks", notice=f"Saved subject and series for {title}.")


@router.post("/artworks/{artwork_id}/status", dependencies=[Depends(verify_csrf)])
async def update_artwork_status_form(
    artwork_id: uuid.UUID,
    new_status: str = Form(...),
    sold_price: str = Form(""),
    next: str | None = None,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    back = _edit_url(artwork_id) if next == "edit" else "/admin/artworks"
    if sold_price.strip() and new_status != ArtworkStatus.sold.value:
        # Not a silent no-op (issue: owner typed a price with status "published" and nothing
        # happened). Nothing is changed.
        return _redirect(back, error=AMOUNT_PAID_SOLD_ONLY)
    artwork = await artworks_service.get_artwork_by_id(db, artwork_id)
    if artwork is not None:
        try:
            price = None
            if new_status == ArtworkStatus.sold.value:
                price = artwork_admin.parse_sale_price(sold_price)
            await artworks_service.set_artwork_status(
                db, artwork, new_status, sold_price=price, actor=admin
            )
        except artworks_service.ArtworkGoneError:
            return _redirect("/admin/artworks", error="Artwork not found.")
        except (
            artworks_service.InvalidArtworkStatusError,
            artworks_service.ArtworkNotPublishableError,
            artwork_admin.ArtworkValidationError,
        ) as exc:
            return _redirect(back, error=str(exc))
        if next == "edit":
            return _redirect(back, notice="Status updated.")
    return RedirectResponse(url=back, status_code=303)


@router.post("/artworks/{artwork_id}/images", dependencies=[Depends(verify_csrf)])
async def artwork_images_upload(
    artwork_id: uuid.UUID,
    files: list[UploadFile] = File(default=[]),
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    back = _edit_url(artwork_id)
    if not storage.configured:
        return _redirect(back, error=STORAGE_NOT_CONFIGURED)
    files = [f for f in files if f.filename]
    if not files:
        return _redirect(back, error="Choose at least one image to upload.")
    uploaded, problems = 0, []
    for upload in files:
        # Only the bytes matter; the filename is shown in error messages (escaped by Jinja)
        # but never used for storage.
        data = await upload.read(image_processing.MAX_UPLOAD_BYTES + 1)
        try:
            await images_service.add_image(db, storage, artwork_id, data)
            uploaded += 1
        except (*IMAGE_USER_ERRORS, StorageNotConfiguredError) as exc:
            problems.append(f"{upload.filename}: {exc}")
            if isinstance(exc, (images_service.ArtworkNotFoundError, images_service.ImageLimitReachedError)):
                break
    notice = f"Uploaded {uploaded} image{'s' if uploaded != 1 else ''}." if uploaded else None
    return _redirect(back, error=" ".join(problems) or None, notice=notice)


async def _image_action(artwork_id: uuid.UUID, action, success: str) -> RedirectResponse:
    try:
        await action()
    except (*IMAGE_USER_ERRORS, StorageNotConfiguredError) as exc:
        if isinstance(exc, StorageNotConfiguredError):
            return _redirect(_edit_url(artwork_id), error=STORAGE_NOT_CONFIGURED)
        return _redirect(_edit_url(artwork_id), error=str(exc))
    return _redirect(_edit_url(artwork_id), notice=success)


@router.get("/artworks/{artwork_id}/images/{image_id}/original")
async def artwork_image_original(
    artwork_id: uuid.UUID,
    image_id: uuid.UUID,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    """The private original, streamed through this server: no storage URL reaches the browser."""
    back = _edit_url(artwork_id)
    image = await db.get(ArtworkImage, image_id)
    if image is None or image.artwork_id != artwork_id:
        return _redirect(back, error=images_service.IMAGE_NOT_FOUND)
    key = image.original_storage_key
    if not key:
        return _redirect(back, error=originals.NOT_STORED)
    try:
        owner = originals.owner_of(image, storage)
        if not owner.owns_private(key):
            return _redirect(back, error="This original belongs to another environment.")
        chunks = await asyncio.to_thread(owner.open_private, key)
    except StorageNotConfiguredError:
        return _redirect(back, error=STORAGE_NOT_CONFIGURED)
    except StorageError as exc:
        return _redirect(back, error=str(exc))
    await originals.record_download(db, admin, image)
    ext = key.rsplit(".", 1)[-1]
    prefix = "compressed-" if image.original_compressed_from_bytes else ""
    return StreamingResponse(
        chunks,
        media_type=originals.content_type_for_key(key),
        headers={
            "Content-Disposition": f'inline; filename="{prefix}original-{image_id}.{ext}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/artworks/{artwork_id}/images/{image_id}/delete", dependencies=[Depends(verify_csrf)])
async def artwork_image_delete(
    artwork_id: uuid.UUID,
    image_id: uuid.UUID,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    return await _image_action(
        artwork_id,
        lambda: images_service.delete_image(db, storage, artwork_id, image_id),
        "Image deleted.",
    )


@router.post("/artworks/{artwork_id}/images/{image_id}/primary", dependencies=[Depends(verify_csrf)])
async def artwork_image_primary(
    artwork_id: uuid.UUID,
    image_id: uuid.UUID,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    return await _image_action(
        artwork_id, lambda: images_service.set_primary(db, artwork_id, image_id), "Primary image set."
    )


@router.post("/artworks/{artwork_id}/images/{image_id}/move", dependencies=[Depends(verify_csrf)])
async def artwork_image_move(
    artwork_id: uuid.UUID,
    image_id: uuid.UUID,
    direction: str = Form(...),
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    step = -1 if direction == "up" else 1
    return await _image_action(
        artwork_id, lambda: images_service.move_image(db, artwork_id, image_id, step), "Image order updated."
    )
