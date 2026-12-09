"""Set a first password on an account that has none (issue #67).

A Google-only account has no current password to prove ownership with, so the caller must present a
fresh Google ID token for the same email instead; a stolen access token alone cannot plant a
lasting password. The route verifies the token (signature, audience, issuer, expiry,
email_verified); this service enforces who it is for and how fresh it is.

Setting a password also marks the email verified: the credential is Google's proof of it, and
without that stamp the next Google sign-in would treat the password as unproven and clear it
(google_signin, #53 option B).
"""
import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import func

from app.core.security import (
    REFRESH_TOKEN_TTL_DAYS,
    generate_opaque_token,
    get_password_hash,
    hash_token,
)
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.services.google_identity import CLOCK_SKEW_SECONDS, GoogleIdentity
from app.services.password_change import (
    PasswordChangeError,
    locked_user_query,
    validate_new_password,
)

MAX_CREDENTIAL_AGE_SECONDS = 5 * 60
ALREADY_HAS_PASSWORD = "This account already has a password. Use change password instead."
GOOGLE_FAILED = "Google sign-in failed"
REVOKED_BY_SET = "password_change"


def _check_credential(user: User, identity: GoogleIdentity, now: float) -> None:
    """Same 401 for every flavour of bad credential, so nothing is revealed about which."""
    if (
        identity.email.casefold() != user.email.casefold()
        or identity.issued_at is None
        or identity.issued_at > now + CLOCK_SKEW_SECONDS  # future-dated
        or now - identity.issued_at > MAX_CREDENTIAL_AGE_SECONDS  # stale
    ):
        raise PasswordChangeError(401, GOOGLE_FAILED)


async def _swap_in_password(db: AsyncSession, user_id: uuid.UUID, password_hash: str) -> bool:
    """Compare-and-swap on a NULL hash: even without the row lock only one racer can win."""
    result = await db.execute(
        update(User)
        .where(User.id == user_id, User.password_hash.is_(None))
        .values(
            password_hash=password_hash,
            must_change_password=False,
            email_verified_at=func.coalesce(User.email_verified_at, func.now()),
            updated_at=func.now(),
        )
    )
    return result.rowcount == 1


async def set_password(
    db: AsyncSession,
    user_id: uuid.UUID,
    identity: GoogleIdentity,
    new_password: str,
    *,
    user_agent: str | None,
    ip_address: str | None,
    now: float | None = None,
) -> tuple[User, str]:
    """Returns (user, raw refresh token of the fresh session). Commits.

    `identity` must come from a GoogleVerifier. Order: lock row, deactivated 401, credential 401,
    already-has-password 400, password policy 422.
    """
    user = (await db.execute(locked_user_query(user_id))).scalars().first()
    if user is None or not user.is_active:
        await db.rollback()
        raise PasswordChangeError(401, "Not authenticated")
    try:
        _check_credential(user, identity, time.time() if now is None else now)
        if user.password_hash:
            raise PasswordChangeError(400, ALREADY_HAS_PASSWORD)
        validate_new_password(new_password)
    except PasswordChangeError:
        await db.rollback()
        raise

    if not await _swap_in_password(db, user.id, get_password_hash(new_password)):
        await db.rollback()
        raise PasswordChangeError(400, ALREADY_HAS_PASSWORD)

    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=func.now(), revoked_reason=REVOKED_BY_SET)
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
