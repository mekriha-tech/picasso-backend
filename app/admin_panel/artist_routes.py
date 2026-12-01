"""Admin: add artists, attach a profile to an existing account, reissue a temporary password
(issue #38). Business rules live in app.services.artist_admin / artist_avatar."""
import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin_panel.auth import get_session_admin_user
from app.admin_panel.csrf import verify_csrf
from app.admin_panel.templates import templates
from app.db.session import get_db
from app.models.user import User
from app.services import artist_admin, image_processing
from app.services.storage import (
    ImageStorage,
    StorageError,
    StorageNotConfiguredError,
    get_image_storage,
)

router = APIRouter()

STORAGE_NOT_CONFIGURED = "Image storage is not configured on this server."
# The result pages carry a credential: never let a browser or proxy keep them.
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _render_form(request: Request, storage: ImageStorage, *, values: dict, errors=None,
                 error=None, status_code=200):
    return templates.TemplateResponse(
        request, "artist_form.html",
        {"values": values, "errors": errors or {}, "error": error,
         "storage_configured": storage.configured},
        status_code=status_code,
    )


async def _read_form(request: Request) -> tuple[dict, bytes | None]:
    form = await request.form()
    values = {name: str(form.get(name) or "") for name in artist_admin.FORM_FIELDS}
    upload = form.get("photo")
    photo = None
    if upload is not None and not isinstance(upload, str) and getattr(upload, "filename", ""):
        photo = await upload.read(image_processing.MAX_UPLOAD_BYTES + 1)
    return values, photo


def _photo_error(exc: Exception) -> tuple[str, int] | None:
    if isinstance(exc, StorageNotConfiguredError):
        return STORAGE_NOT_CONFIGURED, 503
    if isinstance(exc, (image_processing.InvalidImageError, image_processing.ImageTooLargeError)):
        return str(exc), 422
    if isinstance(exc, StorageError):
        return str(exc), 502
    return None


def _credentials_page(request: Request, **context):
    return templates.TemplateResponse(
        request, "artist_credentials.html", context, headers=NO_STORE
    )


@router.get("/artists")
async def artists_list(
    request: Request,
    notice: str | None = None,
    error: str | None = None,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    return templates.TemplateResponse(
        request, "artists_list.html",
        {"artists": await artist_admin.list_artists(db), "notice": notice, "error": error},
    )


@router.get("/artists/new")
async def artist_new_form(
    request: Request,
    admin: User = Depends(get_session_admin_user),
    storage: ImageStorage = Depends(get_image_storage),
):
    values = {name: "" for name in artist_admin.FORM_FIELDS}
    return _render_form(request, storage, values=values)


@router.post("/artists/new", dependencies=[Depends(verify_csrf)])
async def artist_create(
    request: Request,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    values, photo = await _read_form(request)
    try:
        result = await artist_admin.create_artist(db, storage, admin, values, photo)
    except artist_admin.ArtistValidationError as exc:
        return _render_form(request, storage, values=values, errors=exc.errors, status_code=422)
    except artist_admin.ArtistRefusedError as exc:
        return _render_form(request, storage, values=values, error=str(exc), status_code=422)
    except artist_admin.ExistingAccountError as exc:
        return templates.TemplateResponse(
            request, "artist_attach_confirm.html",
            {"values": values, "account": exc.user, "had_photo": photo is not None,
             "storage_configured": storage.configured},
        )
    except Exception as exc:
        problem = _photo_error(exc)
        if problem is None:
            raise
        message, status = problem
        return _render_form(request, storage, values=values, errors={"photo": message},
                            status_code=status)
    return _credentials_page(
        request, user=result.user, profile=result.profile,
        temporary_password=result.temporary_password, created_account=True, reissued=False,
    )


@router.post("/artists/attach", dependencies=[Depends(verify_csrf)])
async def artist_attach(
    request: Request,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    values, photo = await _read_form(request)
    try:
        result = await artist_admin.attach_artist_profile(db, storage, admin, values, photo)
    except artist_admin.ArtistValidationError as exc:
        return _render_form(request, storage, values=values, errors=exc.errors, status_code=422)
    except artist_admin.ArtistRefusedError as exc:
        return _render_form(request, storage, values=values, error=str(exc), status_code=422)
    except Exception as exc:
        problem = _photo_error(exc)
        if problem is None:
            raise
        message, status = problem
        return _render_form(request, storage, values=values, errors={"photo": message},
                            status_code=status)
    return _credentials_page(
        request, user=result.user, profile=result.profile, temporary_password=None,
        created_account=False, reissued=False,
    )


@router.post("/users/{user_id}/reissue-password", dependencies=[Depends(verify_csrf)])
async def reissue_password(
    request: Request,
    user_id: uuid.UUID,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        user, password = await artist_admin.reissue_temporary_password(db, admin, user_id)
    except artist_admin.ArtistRefusedError as exc:
        target = "/admin/users" if str(exc) == "User not found." else f"/admin/users/{user_id}"
        return RedirectResponse(url=f"{target}?error={quote(str(exc))}", status_code=303)
    return _credentials_page(
        request, user=user, profile=None, temporary_password=password,
        created_account=False, reissued=True,
    )
