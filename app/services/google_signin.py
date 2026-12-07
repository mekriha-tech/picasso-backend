"""Google sign-in account rules (design #35, issue #43).

- A verified Google email that matches an account signs in as that account; never a duplicate.
  `users.email` is CITEXT, so the match is case-insensitive.
- An account still holding an admin-issued temporary password (`must_change_password`) loses that
  password and the flag, and every earlier session is revoked.
- Same treatment for a non-admin password account whose email was never verified (#53, option B):
  registration does not prove ownership, so someone else may have set that password. Admins are
  exempt (the HTML admin panel needs a password). Linking sets `email_verified_at`, so this happens
  at most once.
- Nothing here ever sets `is_admin`.
"""
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import Select, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import func

from app.core.security import REFRESH_TOKEN_TTL_DAYS, generate_opaque_token, hash_token
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.services.google_identity import GoogleIdentity

REVOKED_BY_LINK = "google_link"


class AccountDeactivatedError(Exception):
    pass


def locked_user_by_email(email: str) -> Select:
    """Row lock so linking serialises with password change/reissue on the same account."""
    return (
        select(User)
        .where(User.email == email)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def _find_locked(db: AsyncSession, email: str) -> User | None:
    return (await db.execute(locked_user_by_email(email))).scalars().first()


async def _find_or_create(db: AsyncSession, identity: GoogleIdentity) -> User:
    user = await _find_locked(db, identity.email)
    if user is not None:
        return user
    user = User(
        id=uuid.uuid4(),
        email=identity.email,
        full_name=identity.name or identity.email.split("@")[0],
        avatar_url=identity.picture,
        password_hash=None,
        email_verified_at=datetime.now(timezone.utc),
        is_admin=False,
        is_active=True,
        must_change_password=False,
    )
    db.add(user)
    try:
        await db.flush()
        return user
    except IntegrityError:
        # A concurrent first sign-in (or registration) took the email between SELECT and INSERT.
        await db.rollback()
        existing = await _find_locked(db, identity.email)
        if existing is None:
            raise
        return existing


async def sign_in(
    db: AsyncSession,
    identity: GoogleIdentity,
    *,
    user_agent: str | None,
    ip_address: str | None,
) -> tuple[User, str]:
    """Returns (user, raw refresh token of the new session). Commits.

    `identity` must come from a GoogleVerifier: its email is trusted as Google-verified.
    """
    user = await _find_or_create(db, identity)
    if not user.is_active:
        await db.rollback()
        raise AccountDeactivatedError()

    unproven_password = (
        user.password_hash is not None and user.email_verified_at is None and not user.is_admin
    )
    if user.must_change_password or unproven_password:
        # A temporary password was handed over by hand, and an unverified one may belong to whoever
        # registered the address first: drop it and anything opened with it.
        user.password_hash = None
        user.must_change_password = False
        await db.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=func.now(), revoked_reason=REVOKED_BY_LINK)
        )

    now = datetime.now(timezone.utc)
    if user.email_verified_at is None:
        user.email_verified_at = now
    if not user.avatar_url and identity.picture:
        user.avatar_url = identity.picture
    user.last_login_at = now

    raw_token = generate_opaque_token()
    db.add(
        RefreshToken(
            user_id=user.id,
            token_hash=hash_token(raw_token),
            family_id=uuid.uuid4(),
            expires_at=now + timedelta(days=REFRESH_TOKEN_TTL_DAYS),
            user_agent=user_agent,
            ip_address=ip_address,
        )
    )
    await db.commit()
    await db.refresh(user)
    return user, raw_token
