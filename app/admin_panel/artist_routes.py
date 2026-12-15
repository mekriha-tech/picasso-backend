"""Admin: add artists, attach a profile to an existing account, reissue a temporary password
(issue #38), edit a profile (issue #82). Business rules live in app.services.artist_admin /
artist_profile_edit / artist_avatar."""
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
from app.services import artist_admin, artist_profile_edit, image_processing
from app.services.artist_profile import ProfileValidationError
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


async def _read_photo(form) -> bytes | None:
    upload = form.get("photo")
    if upload is None or isinstance(upload, str) or not getattr(upload, "filename", ""):
        return None
    return await upload.read(image_processing.MAX_UPLOAD_BYTES + 1)


async def _read_form(request: Request) -> tuple[dict, bytes | None]:
    form = await request.form()
    values = {name: str(form.get(name) or "") for name in artist_admin.FORM_FIELDS}
    return values, await _read_photo(form)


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


NOT_FOUND_URL = f"/admin/artists?error={quote('Artist not found.')}"


async def _edit_page(
    request: Request, db: AsyncSession, storage: ImageStorage, artist_id: uuid.UUID, *,
    values: dict | None = None, seen: str | None = None, tier_value: str | None = None, errors=None, error=None, notice=None,
    status_code: int = 200,
):
    try:
        profile, user = await artist_profile_edit.get_artist(db, artist_id)
    except artist_profile_edit.ArtistNotFoundError:
        return RedirectResponse(url=NOT_FOUND_URL, status_code=303)
    return templates.TemplateResponse(
        request, "artist_edit.html",
        {
            "profile": profile, "account": user,
            **artist_profile_edit.tier_context(profile),
            **({"tier_value": tier_value} if tier_value is not None else {}),
            "values": values or artist_profile_edit.form_values(profile, user),
            # A rejected form keeps the version it was based on, so resubmitting it stays rejected.
            "seen": seen if seen is not None else artist_profile_edit.seen_token(profile, user),
            "errors": errors or {}, "error": error, "notice": notice,
            "stale": error == artist_profile_edit.STALE,
            "storage_configured": storage.configured,
        },
        status_code=status_code,
    )


@router.get("/artists/{artist_id}/edit")
async def artist_edit_form(
    request: Request,
    artist_id: uuid.UUID,
    notice: str | None = None,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    return await _edit_page(request, db, storage, artist_id, notice=notice)


@router.post("/artists/{artist_id}/edit", dependencies=[Depends(verify_csrf)])
async def artist_edit(
    request: Request,
    artist_id: uuid.UUID,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    form = await request.form()
    values = {name: str(form.get(name) or "") for name in artist_profile_edit.TEXT_FIELDS}
    seen = str(form.get("seen") or "")
    photo = await _read_photo(form)
    remove_photo = bool(form.get("remove_photo"))
    tier = str(form.get("tier")) if "tier" in form else artist_profile_edit.KEEP_TIER
    failure: dict = {}
    try:
        changed = await artist_profile_edit.update_artist(
            db, storage, admin, artist_id, values, seen=seen, photo=photo,
            remove_photo=remove_photo, tier=tier,
        )
    except artist_profile_edit.ArtistNotFoundError:
        return RedirectResponse(url=NOT_FOUND_URL, status_code=303)
    except artist_profile_edit.StaleProfileError as exc:
        failure = {"error": str(exc), "status_code": 409}
    except ProfileValidationError as exc:
        failure = {"errors": {k: v[0] for k, v in exc.errors.items()}, "status_code": 422}
    except artist_profile_edit.PhotoChoiceError as exc:
        failure = {"errors": {"photo": str(exc)}, "status_code": 422}
    except Exception as exc:
        problem = _photo_error(exc)
        if problem is None:
            raise
        message, status = problem
        failure = {"errors": {"photo": message}, "status_code": status}
    else:
        notice = "Profile saved." if changed else "Nothing to change."
        return RedirectResponse(
            url=f"/admin/artists/{artist_id}/edit?notice={quote(notice)}", status_code=303
        )
    return await _edit_page(
        request, db, storage, artist_id, values=values, seen=seen,
        tier_value=None if tier is artist_profile_edit.KEEP_TIER else tier, **failure,
    )
