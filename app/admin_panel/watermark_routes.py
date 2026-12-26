"""Admin: watermark strength per artwork image. Rules live in app.services.watermark_strength."""
import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin_panel.auth import get_session_admin_user
from app.admin_panel.csrf import verify_csrf
from app.admin_panel.templates import templates
from app.db.session import get_db
from app.models.user import User
from app.services import artwork_images, image_processing
from app.services import watermark_strength as service
from app.services.storage import (
    ImageStorage,
    StorageError,
    StorageNotConfiguredError,
    get_image_storage,
)

router = APIRouter()

NOT_CONFIGURED = "Image storage is not configured on this server."
USER_ERRORS = (
    service.WatermarkError,
    artwork_images.ArtworkNotFoundError,
    image_processing.InvalidImageError,
    image_processing.ImageTooLargeError,
    StorageError,
    StorageNotConfiguredError,
)


def _message(exc: Exception) -> str:
    return NOT_CONFIGURED if isinstance(exc, StorageNotConfiguredError) else str(exc)


def _back_url(artwork_id: uuid.UUID, back: str) -> str:
    # `back` only picks between two fixed pages, so it cannot redirect anywhere else.
    return f"/admin/reviews/{artwork_id}" if back == "review" else f"/admin/artworks/{artwork_id}/edit"


def _redirect(url: str, *, notice: str | None = None, error: str | None = None) -> RedirectResponse:
    params = [f"{k}={quote(v)}" for k, v in (("notice", notice), ("error", error)) if v]
    return RedirectResponse(url=url + ("?" + "&".join(params) if params else ""), status_code=303)


@router.get("/artworks/{artwork_id}/images/{image_id}/watermark")
async def watermark_preview_page(
    request: Request,
    artwork_id: uuid.UUID,
    image_id: uuid.UUID,
    preset: str = "",
    custom: str = "",
    next: str = "edit",
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    back_url = _back_url(artwork_id, next)
    try:
        strength = service.parse_strength(custom.strip() or preset)
        artwork, image, image_count = await service.get_changeable(db, artwork_id, image_id)
    except service.WatermarkError as exc:
        return _redirect(back_url, error=str(exc))
    return templates.TemplateResponse(
        request,
        "watermark_preview.html",
        {
            "artwork": artwork, "image": image, "image_count": image_count, "strength": strength,
            "current": service.current_strength(image), "back": next, "back_url": back_url,
        },
    )


@router.get("/artworks/{artwork_id}/images/{image_id}/watermark/preview")
async def watermark_preview_image(
    artwork_id: uuid.UUID,
    image_id: uuid.UUID,
    strength: str = "",
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    """Rendered on the fly and returned to the signed-in admin only: never stored, never cached."""
    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    try:
        data = await service.preview(db, storage, artwork_id, image_id, service.parse_strength(strength))
    except USER_ERRORS as exc:
        return Response(_message(exc), status_code=422, media_type="text/plain", headers=headers)
    return Response(data, media_type=image_processing.OUTPUT_CONTENT_TYPE, headers=headers)


@router.post("/artworks/{artwork_id}/images/{image_id}/watermark", dependencies=[Depends(verify_csrf)])
async def watermark_apply(
    artwork_id: uuid.UUID,
    image_id: uuid.UUID,
    strength: str = Form(default=""),
    next: str = Form(default="edit"),
    all_images: str = Form(default=""),
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    back_url = _back_url(artwork_id, next)
    try:
        value = service.parse_strength(strength)
        if all_images == "1":
            report = await service.apply_to_all(db, storage, admin, artwork_id, value)
        else:
            report = service.Report.of(
                await service.apply_strength(db, storage, admin, artwork_id, image_id, value)
            )
    except USER_ERRORS as exc:
        return _redirect(back_url, error=_message(exc))
    return _redirect(back_url, notice=report.notice(value), error=" ".join(report.problems) or None)
