from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_optional_user, vary_on_authorization
from app.db.session import get_db
from app.models.user import User
from app.schemas.exhibition import ExhibitionDetailOut, ExhibitionsOut
from app.services import exhibitions as exhibitions_service

router = APIRouter()


@router.get(
    "/exhibitions", response_model=ExhibitionsOut, dependencies=[Depends(vary_on_authorization)]
)
async def list_exhibitions_route(
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    items = await exhibitions_service.list_published_exhibitions(
        db, viewer_id=user.id if user else None
    )
    return {"items": items}


# exclude_unset: the service only sets the keys that apply, so vr_tour_url and artworks are truly
# absent (not null) for the other viewer kind and for a locked gallery. Nullable keys that are
# set stay.
@router.get(
    "/exhibitions/{slug}",
    response_model=ExhibitionDetailOut,
    response_model_exclude_unset=True,
    dependencies=[Depends(vary_on_authorization)],
)
async def get_exhibition_route(
    slug: str,
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    exhibition = await exhibitions_service.get_published_exhibition(
        db, slug, viewer_id=user.id if user else None
    )
    if exhibition is None:
        raise HTTPException(status_code=404, detail="Exhibition not found")
    return exhibition
