"""Admin: bulk-add an artist's artworks from photos, review them in a grid, and import details
from a CSV (issue #39). Business rules live in app.services.bulk_artworks / artwork_csv.

The POST routes parse their forms themselves instead of declaring Form/File parameters: FastAPI
would read the whole body before the admin check, and Starlette's default of 1000 fields is too
small for the review grid. Order here: admin session, body size, parse, CSRF.
"""
import base64
import binascii
import uuid
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from app.admin_panel.auth import get_session_admin_user
from app.admin_panel.csrf import check_csrf
from app.admin_panel.templates import templates
from app.db.session import get_db
from app.models.artwork import ARTWORK_SUBJECTS, ListingType
from app.models.user import User
from app.services import artwork_admin, artwork_csv, bulk_artworks, image_processing
from app.services import series as series_service
from app.services.storage import ImageStorage, get_image_storage

router = APIRouter()

PREFIX = "/artists/{artist_profile_id}/bulk-artworks"
STORAGE_NOT_CONFIGURED = "Image storage is not configured on this server."
MAX_REVIEW_REQUEST_BYTES = 20 * 1024 * 1024
MAX_CSV_REQUEST_BYTES = 2 * 1024 * 1024
STALE_PREVIEW = (
    "The drafts or the data changed since the preview, so nothing was written. "
    "Check this new preview and confirm again."
)


@asynccontextmanager
async def _checked_form(request: Request, max_bytes: int, **limits):
    length = request.headers.get("content-length", "")
    if not length.isdecimal():
        raise HTTPException(status_code=411, detail="Content-Length is required.")
    if int(length) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"The upload is too large (limit {max_bytes // (1024 * 1024)} MB). "
            "Send fewer or smaller files.",
        )
    async with request.form(**limits) as form:
        check_csrf(request, str(form.get("csrf_token") or ""))
        yield form


def _unknown_artist() -> RedirectResponse:
    return RedirectResponse(
        url=f"/admin/artists?error={quote('Artist not found.')}", status_code=303
    )


def _render(request, template, artist_id, artist_name, status_code=200, **context):
    return templates.TemplateResponse(
        request,
        template,
        {"artist_id": artist_id, "artist_name": artist_name,
         "base": f"/admin/artists/{artist_id}/bulk-artworks", **context},
        status_code=status_code,
    )


def _upload_page(request, artist_id, artist_name, storage, *, results=(), error=None,
                 status_code=200):
    return _render(
        request, "bulk_upload.html", artist_id, artist_name, status_code,
        results=results, error=error, max_files=bulk_artworks.MAX_FILES_PER_BATCH,
        storage_configured=storage.configured,
        created=sum(r.outcome == "created" for r in results),
    )


@router.get(PREFIX)
async def bulk_upload_form(
    request: Request,
    artist_profile_id: uuid.UUID,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    name = await bulk_artworks.get_artist_name(db, artist_profile_id)
    if name is None:
        return _unknown_artist()
    return _upload_page(request, artist_profile_id, name, storage)


@router.post(PREFIX)
async def bulk_upload(
    request: Request,
    artist_profile_id: uuid.UUID,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
    storage: ImageStorage = Depends(get_image_storage),
):
    async with _checked_form(request, bulk_artworks.MAX_REQUEST_BYTES, max_files=100) as form:
        name = await bulk_artworks.get_artist_name(db, artist_profile_id)
        if name is None:
            return _unknown_artist()

        def page(**kw):
            return _upload_page(request, artist_profile_id, name, storage, **kw)

        files = [f for f in form.getlist("files") if isinstance(f, UploadFile) and f.filename]
        if not storage.configured:
            return page(error=STORAGE_NOT_CONFIGURED, status_code=503)
        if not files:
            return page(error="Choose at least one image to upload.", status_code=422)
        limit = bulk_artworks.MAX_FILES_PER_BATCH
        if len(files) > limit:
            return page(
                error=f"You chose {len(files)} files. Upload at most {limit} at a time; "
                "nothing was uploaded.",
                status_code=422,
            )
        allow_duplicate = bool(form.get("allow_duplicates"))
        titles = await bulk_artworks.draft_titles(db, artist_profile_id)
        results = []
        for upload in files:  # one at a time: only one decoded image in memory
            data = await upload.read(image_processing.MAX_UPLOAD_BYTES + 1)
            results.append(
                await bulk_artworks.upload_photo(
                    db, storage, artist_profile_id, upload.filename, data, titles,
                    allow_duplicate,
                )
            )
        return page(results=results)


async def _review_page(request, db, artist_id, artist_name, results=()):
    by_id = {r.artwork_id: r for r in results}
    rows = []
    for artwork, thumbnail in await bulk_artworks.list_drafts(db, artist_id):
        result = by_id.get(artwork.id)
        values = artwork_admin.form_values(artwork)
        if result is not None and not result.saved:
            values = result.values  # keep what was typed so it can be corrected
        rows.append({
            "artwork": artwork,
            "thumbnail": thumbnail,
            "values": values,
            "errors": result.errors if result else [],
        })
    shown = {row["artwork"].id for row in rows}
    summary = None
    if results:
        summary = {
            "saved": sum(r.saved for r in results),
            "published": sum(r.published for r in results),
            "failed": sum(bool(r.errors) for r in results),
        }
    return _render(
        request, "bulk_review.html", artist_id, artist_name,
        422 if summary and summary["failed"] else 200,
        rows=rows, summary=summary,
        subjects=ARTWORK_SUBJECTS,
        series_names=await series_service.artist_series(db, artist_id),
        other_errors=[e for r in results if r.artwork_id not in shown for e in r.errors],
        # Auctions are not built yet (PRD rule 8).
        listing_types=[t.value for t in ListingType if t != ListingType.auction],
    )


@router.get(PREFIX + "/review")
async def bulk_review(
    request: Request,
    artist_profile_id: uuid.UUID,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    name = await bulk_artworks.get_artist_name(db, artist_profile_id)
    if name is None:
        return _unknown_artist()
    return await _review_page(request, db, artist_profile_id, name)


@router.post(PREFIX + "/review")
async def bulk_review_save(
    request: Request,
    artist_profile_id: uuid.UUID,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    async with _checked_form(request, MAX_REVIEW_REQUEST_BYTES, max_fields=20_000) as form:
        name = await bulk_artworks.get_artist_name(db, artist_profile_id)
        if name is None:
            return _unknown_artist()
        rows = []
        for raw_id in dict.fromkeys(str(v) for v in form.getlist("artwork_id")):
            values = {
                field: str(form.get(f"{raw_id}-{field}") or "").replace("\r\n", "\n")
                for field in bulk_artworks.GRID_FIELDS
                if f"{raw_id}-{field}" in form or field not in bulk_artworks.KEEP_IF_NOT_SENT
            }
            rows.append((raw_id, values, bool(form.get(f"{raw_id}-publish"))))
        results = await bulk_artworks.save_review_rows(db, artist_profile_id, rows)
    return await _review_page(request, db, artist_profile_id, name, results)


def _csv_page(request, artist_id, artist_name, *, status_code=200, **context):
    return _render(
        request, "bulk_csv.html", artist_id, artist_name, status_code,
        columns=artwork_csv.COLUMNS, **context,
    )


def _preview_page(request, artist_id, artist_name, data: bytes, plan, **kw):
    return _csv_page(
        request, artist_id, artist_name, plan=plan,
        csv_data=base64.b64encode(data).decode(),
        applicable=sum(r.will_apply for r in plan.rows), **kw,
    )


@router.get(PREFIX + "/csv")
async def bulk_csv_form(
    request: Request,
    artist_profile_id: uuid.UUID,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    name = await bulk_artworks.get_artist_name(db, artist_profile_id)
    if name is None:
        return _unknown_artist()
    return _csv_page(request, artist_profile_id, name)


@router.post(PREFIX + "/csv/preview")
async def bulk_csv_preview(
    request: Request,
    artist_profile_id: uuid.UUID,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    async with _checked_form(request, MAX_CSV_REQUEST_BYTES) as form:
        name = await bulk_artworks.get_artist_name(db, artist_profile_id)
        if name is None:
            return _unknown_artist()
        upload = form.get("file")
        if not isinstance(upload, UploadFile) or not upload.filename:
            return _csv_page(
                request, artist_profile_id, name, error="Choose a CSV file.", status_code=422
            )
        data = await upload.read(artwork_csv.MAX_CSV_BYTES + 1)
    try:
        plan = await artwork_csv.build_plan(db, artist_profile_id, data)
    except artwork_csv.CsvError as exc:
        return _csv_page(request, artist_profile_id, name, error=str(exc), status_code=422)
    return _preview_page(request, artist_profile_id, name, data, plan)


@router.post(PREFIX + "/csv/apply")
async def bulk_csv_apply(
    request: Request,
    artist_profile_id: uuid.UUID,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    async with _checked_form(request, MAX_CSV_REQUEST_BYTES) as form:
        name = await bulk_artworks.get_artist_name(db, artist_profile_id)
        if name is None:
            return _unknown_artist()
        encoded = str(form.get("csv_data") or "")
        digest = str(form.get("digest") or "")
    try:
        data = base64.b64decode(encoded, validate=True)
        plan = await artwork_csv.build_plan(db, artist_profile_id, data)
    except (binascii.Error, ValueError, artwork_csv.CsvError):
        return _csv_page(
            request, artist_profile_id, name, status_code=422,
            error="The import data could not be read. Upload the CSV again.",
        )
    if digest != plan.digest:
        return _preview_page(
            request, artist_profile_id, name, data, plan, error=STALE_PREVIEW, status_code=409
        )
    updated = await artwork_csv.apply_plan(db, artist_profile_id, plan)
    return _csv_page(request, artist_profile_id, name, applied=plan, updated=len(updated))
