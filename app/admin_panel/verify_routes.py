"""Admin: "Check an image" (issue #111). Upload a suspect image and see whether it carries the
hidden Canvico mark, which registered image it matches, and download the evidence.

Admin session only. There is no public or API route for this on purpose, so nobody can probe what
is hidden in the pixels. Order: admin session, body size, form parse, CSRF, rate limit, then the
CPU-heavy check (one at a time, in a worker thread). The image bytes are never stored or logged;
only the sha256 and the admin id are.
"""
import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from app.admin_panel.auth import get_session_admin_user
from app.admin_panel.csrf import check_csrf
from app.admin_panel.templates import templates
from app.db.session import get_db
from app.models.user import User
from app.services import image_processing, image_verification
from app.services.rate_limit import RateLimiter

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_REQUEST_BYTES = image_processing.MAX_UPLOAD_BYTES + 256 * 1024
RATE_LIMIT_MESSAGE = "Too many checks in a short time. Wait a few minutes and try again."
BUSY_MESSAGE = "Another check is still running. Try again in a moment."
NO_FILE_MESSAGE = "Choose an image file to check."
OUTPUTS = ("html", "json", "text")

limiter = RateLimiter(limit=10, window_seconds=600)  # per admin
_busy = asyncio.Lock()  # one image analysis at a time: it is CPU and memory heavy


def _page(request: Request, *, error: str | None = None, report: dict | None = None, status_code: int = 200):
    response = templates.TemplateResponse(
        request, "verify_image.html", {"error": error, "report": report}, status_code=status_code
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/verify-image")
async def verify_form(request: Request, admin: User = Depends(get_session_admin_user)):
    return _page(request)


@router.post("/verify-image")
async def verify_submit(
    request: Request,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    length = request.headers.get("content-length", "")
    if not length.isdecimal():
        raise HTTPException(status_code=411, detail="Content-Length is required.")
    if int(length) > MAX_REQUEST_BYTES:
        raise HTTPException(status_code=413, detail=image_processing.TOO_LARGE_MESSAGE)

    async with request.form(max_files=1, max_fields=4) as form:
        check_csrf(request, str(form.get("csrf_token") or ""))
        output = str(form.get("output") or "html")
        upload = form.get("file")
        if output not in OUTPUTS:
            output = "html"
        if not isinstance(upload, UploadFile):
            return _page(request, error=NO_FILE_MESSAGE, status_code=422)
        data = await upload.read(image_processing.MAX_UPLOAD_BYTES + 1)

    if not limiter.allow(str(admin.id)):
        return _page(request, error=RATE_LIMIT_MESSAGE, status_code=429)
    if _busy.locked():
        return _page(request, error=BUSY_MESSAGE, status_code=429)

    async with _busy:
        try:
            analysis = await asyncio.to_thread(image_verification.analyse_suspect, data)
        except (image_processing.InvalidImageError, image_processing.ImageTooLargeError) as exc:
            return _page(request, error=str(exc), status_code=422)
    del data
    report = await image_verification.build_report(db, analysis)
    logger.info(
        "image check by admin %s: sha256=%s level=%s", admin.id, analysis["sha256"], report["level"]
    )

    headers = {"Cache-Control": "no-store"}
    name = f"canvico-origin-check-{analysis['sha256'][:12]}"
    if output == "json":
        headers["Content-Disposition"] = f'attachment; filename="{name}.json"'
        return JSONResponse(report, headers=headers)
    if output == "text":
        headers["Content-Disposition"] = f'attachment; filename="{name}.txt"'
        return PlainTextResponse(image_verification.render_text(report), headers=headers)
    return _page(request, report=report)
