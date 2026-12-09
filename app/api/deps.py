import uuid
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import decode_access_token
from app.db.session import get_db
from app.models.artist_profile import ArtistProfile
from app.models.user import ArtistStatus, User

# auto_error=False so a missing header raises our own 401 body instead of FastAPI's
_bearer_scheme = HTTPBearer(auto_error=False)


# While users.must_change_password is true, ONLY these (method, path) pairs may be called with
# the account's token; everything else answers 403 password_change_required. Enforced in
# get_current_user so a new endpoint cannot forget it. Exact match, so it fails closed.
# (logout and refresh do not authenticate through get_current_user; they are listed so the
# contract is written down in one place.)
PASSWORD_CHANGE_REQUIRED = "password_change_required"
_AUTH = f"{settings.API_V1_PREFIX}/auth"
PASSWORD_CHANGE_ALLOWED = {
    ("GET", f"{_AUTH}/me"),
    ("POST", f"{_AUTH}/password/change"),
    ("POST", f"{_AUTH}/logout"),
    ("POST", f"{_AUTH}/refresh"),
}


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Verifies the access-token JWT and re-reads the user row from the DB.

    Per PRD rule 26, authorisation is never taken from the token's claims alone -
    the access token here only carries `sub`, so every request re-checks
    is_admin/artist_status fresh instead of trusting anything cached in the JWT.
    """
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if credentials is None:
        raise unauthorized

    user_id = decode_access_token(credentials.credentials)
    if user_id is None:
        raise unauthorized
    try:
        user_uuid = uuid.UUID(str(user_id))
    except ValueError:
        raise unauthorized

    result = await db.execute(select(User).where(User.id == user_uuid))
    user = result.scalars().first()
    # Deactivated accounts get the same 401 as an unknown user: don't reveal the state.
    if user is None or not user.is_active:
        raise unauthorized

    if user.must_change_password and (request.method, request.url.path) not in PASSWORD_CHANGE_ALLOWED:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=PASSWORD_CHANGE_REQUIRED)

    return user


async def get_optional_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User | None:
    """None for an anonymous request. A token that is present but invalid or expired is a 401,
    not a silent downgrade to anonymous, so the client knows to refresh instead of quietly
    showing a logged-in user the logged-out teaser."""
    if credentials is None:
        return None
    return await get_current_user(request, credentials, db)


async def get_viewer_or_none(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User | None:
    """The signed-in user, or None for any request that cannot be one (no token, a bad or expired
    token, a deactivated account, a must-change-password account). Never raises. For public
    endpoints that have always ignored the Authorization header and only use it to personalise
    (in_wishlist), so a stale token must not turn them into a 401."""
    try:
        return await get_optional_user(request, credentials, db)
    except HTTPException:
        return None


def vary_on_authorization(request: Request, response: Response) -> None:
    """For public endpoints whose body depends on who asks (in_wishlist, teaser): tell caches the
    response varies by Authorization, and never let a shared cache store one sent with a token."""
    response.headers["Vary"] = "Authorization"
    if request.headers.get("authorization"):
        response.headers["Cache-Control"] = "private, no-store"


async def get_current_admin_user(
    current_user: User = Depends(get_current_user),
) -> User:
    if not current_user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return current_user


ARTIST_ACCESS_REQUIRED = "Artist access required"
ARTIST_PROFILE_NOT_FOUND = "Artist profile not found"


@dataclass(frozen=True)
class ApprovedArtist:
    user: User
    profile: ArtistProfile


async def require_approved_artist(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ApprovedArtist:
    """Gate for every artist-owned endpoint (`/me/artist-profile*`, later `/studio/*`).

    Authentication, deactivation and the must_change_password block all come from
    `get_current_user` (401 / 403 password_change_required). Then: 403 `Artist access required`
    unless artist_status is approved, 404 if the approved user has no profile row. The profile
    returned is always the caller's own (looked up by user id), so handlers can never be pointed
    at another artist's data through an id in the URL or body.
    """
    if current_user.artist_status != ArtistStatus.approved:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=ARTIST_ACCESS_REQUIRED)
    profile = (
        await db.execute(select(ArtistProfile).where(ArtistProfile.user_id == current_user.id))
    ).scalars().first()
    if profile is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ARTIST_PROFILE_NOT_FOUND)
    return ApprovedArtist(user=current_user, profile=profile)
