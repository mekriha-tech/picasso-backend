"""Admin: the artwork review queue (issue #59). Rules live in app.services.artwork_review."""
import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin_panel.auth import get_session_admin_user
from app.admin_panel.csrf import verify_csrf
from app.admin_panel.templates import templates
from app.db.session import get_db
from app.models.artwork import ArtworkStatus, ListingType
from app.models.user import User
from app.services import artwork_admin, artwork_review, watermark_strength
from app.services import artwork_images as images_service
from app.services import artworks as artworks_service

router = APIRouter()

NOT_FOUND = "Artwork not found."


def _queue(*, notice: str | None = None, error: str | None = None) -> RedirectResponse:
    url = "/admin/reviews"
    if error:
        url += f"?error={quote(error)}"
    elif notice:
        url += f"?notice={quote(notice)}"
    return RedirectResponse(url=url, status_code=303)


async def _detail_page(
    request: Request,
    db: AsyncSession,
    artwork_id: uuid.UUID,
    *,
    values: dict | None = None,
    errors: dict | None = None,
    status_code: int = 200,
    notice: str | None = None,
    error: str | None = None,
):
    artwork = await artworks_service.get_artwork_by_id(db, artwork_id)
    if artwork is None:
        return _queue(error=NOT_FOUND)
    if artwork.status != ArtworkStatus.pending_review:
        return _queue(error=artwork_review.NOT_PENDING)
    artists = dict(await artwork_admin.list_artist_choices(db))
    images = await images_service.list_images(db, artwork.id)
    return templates.TemplateResponse(
        request,
        "review_detail.html",
        {
            "notice": notice,
            "error": error,
            **watermark_strength.card_context(images),
            "artwork": artwork,
            "artist_name": artists.get(artwork.artist_id, ""),
            "images": images,
            "values": {**artwork_admin.form_values(artwork), "note": "", **(values or {})},
            "errors": errors or {},
            "seen": artwork_review.submission_token(artwork),
            # Auctions are not built yet (PRD rule 8).
            "listing_types": [t.value for t in ListingType if t != ListingType.auction],
            "max_note": artwork_review.MAX_NOTE_LENGTH,
        },
        status_code=status_code,
    )


@router.get("/reviews")
async def review_queue(
    request: Request,
    notice: str | None = None,
    error: str | None = None,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    return templates.TemplateResponse(
        request,
        "reviews_list.html",
        {"rows": await artwork_review.list_pending(db), "notice": notice, "error": error},
    )


@router.get("/reviews/{artwork_id}")
async def review_detail(
    request: Request,
    artwork_id: uuid.UUID,
    notice: str | None = None,
    error: str | None = None,
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    return await _detail_page(request, db, artwork_id, notice=notice, error=error)


@router.post("/reviews/{artwork_id}/approve", dependencies=[Depends(verify_csrf)])
async def review_approve(
    request: Request,
    artwork_id: uuid.UUID,
    listing_type: str = Form(default=""),
    price: str = Form(default=""),
    seen: str = Form(default=""),
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        artwork = await artwork_review.approve(
            db, admin, artwork_id, listing_type=listing_type, price=price, seen=seen
        )
    except images_service.ArtworkNotFoundError:
        return _queue(error=NOT_FOUND)
    except artwork_review.ReviewStateError as exc:
        return _queue(error=str(exc))
    except artwork_admin.ArtworkValidationError as exc:
        errors = exc.errors
    except artworks_service.ArtworkNotPublishableError as exc:
        errors = {"approve": str(exc)}
    else:
        return _queue(notice=f"Approved and published {artwork.title}.")
    return await _detail_page(
        request, db, artwork_id, values={"listing_type": listing_type, "price": price},
        errors=errors, status_code=422,
    )


@router.post("/reviews/{artwork_id}/send-back", dependencies=[Depends(verify_csrf)])
async def review_send_back(
    request: Request,
    artwork_id: uuid.UUID,
    note: str = Form(default=""),
    seen: str = Form(default=""),
    admin: User = Depends(get_session_admin_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        artwork = await artwork_review.send_back(db, admin, artwork_id, note=note, seen=seen)
    except images_service.ArtworkNotFoundError:
        return _queue(error=NOT_FOUND)
    except artwork_review.ReviewStateError as exc:
        return _queue(error=str(exc))
    except artwork_admin.ArtworkValidationError as exc:
        return await _detail_page(
            request, db, artwork_id, values={"note": note}, errors=exc.errors, status_code=422
        )
    return _queue(notice=f"Sent {artwork.title} back to the artist.")
