"""Change-password business rules (temporary-password flow, issue #40)."""
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import Select, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import func

from app.core.security import (
    REFRESH_TOKEN_TTL_DAYS,
    generate_opaque_token,
    get_password_hash,
    hash_token,
    verify_password,
)
from app.models.refresh_token import RefreshToken
from app.models.user import User

CURRENT_PASSWORD_INCORRECT = "Current password is incorrect"
NO_PASSWORD_SET = (
    "This account has no password because it signs in with Google. "
    "Use Google sign-in instead."
)
SAME_PASSWORD = "New password must be different from your current password"
PASSWORD_EMPTY = "Password must not be empty"
PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128
PASSWORD_TOO_SHORT = f"Password must be at least {PASSWORD_MIN_LENGTH} characters"
PASSWORD_TOO_LONG = f"Password must be at most {PASSWORD_MAX_LENGTH} characters"


class PasswordChangeError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def validate_new_password(new_password: str) -> None:
    """The one password rule, shared by POST /auth/register and POST /auth/password/change
    (decision on issue #46): 8 to 128 characters. Raises PasswordChangeError(422)."""
    if not new_password:
        raise PasswordChangeError(422, PASSWORD_EMPTY)
    if len(new_password) < PASSWORD_MIN_LENGTH:
        raise PasswordChangeError(422, PASSWORD_TOO_SHORT)
    if len(new_password) > PASSWORD_MAX_LENGTH:
        raise PasswordChangeError(422, PASSWORD_TOO_LONG)


def locked_user_query(user_id: uuid.UUID) -> Select:
    """Row-locks the user so concurrent change requests serialise: the loser re-reads the
    already-changed hash and fails the current-password check."""
    return (
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def change_password(
    db: AsyncSession,
    user_id: uuid.UUID,
    current_password: str,
    new_password: str,
    *,
    user_agent: str | None,
    ip_address: str | None,
) -> tuple[User, str]:
    """Returns (user, raw refresh token of the fresh session). Commits."""
    user = (await db.execute(locked_user_query(user_id))).scalars().first()
    if user is None or not user.is_active:
        await db.rollback()
        raise PasswordChangeError(401, "Not authenticated")
    if not user.password_hash:
        await db.rollback()
        raise PasswordChangeError(400, NO_PASSWORD_SET)
    if not verify_password(current_password, user.password_hash):
        await db.rollback()
        raise PasswordChangeError(400, CURRENT_PASSWORD_INCORRECT)
    try:
        validate_new_password(new_password)
        if verify_password(new_password, user.password_hash):
            raise PasswordChangeError(422, SAME_PASSWORD)
    except PasswordChangeError:
        await db.rollback()
        raise

    old_hash = user.password_hash
    # Compare-and-swap on the old hash: even without the row lock, only one of two racing
    # requests can win.
    swapped = await db.execute(
        update(User)
        .where(User.id == user.id, User.password_hash == old_hash)
        .values(
            password_hash=get_password_hash(new_password),
            must_change_password=False,
            updated_at=func.now(),
        )
    )
    if swapped.rowcount != 1:
        await db.rollback()
        raise PasswordChangeError(400, CURRENT_PASSWORD_INCORRECT)

    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=func.now(), revoked_reason="password_change")
    )
    raw_token = generate_opaque_token()
    db.add(
        RefreshToken(
            user_id=user.id,
            token_hash=hash_token(raw_token),
            family_id=uuid.uuid4(),
            expires_at=datetime.now(timezone.utc) + timedelta(days=REFRESH_TOKEN_TTL_DAYS),
            user_agent=user_agent,
            ip_address=ip_address,
        )
    )
    await db.commit()
    await db.refresh(user)
    return user, raw_token
