"""Admin-created artists (issue #38): create an account + profile, attach a profile to an existing
buyer account, and reissue a temporary password.

Rules that matter:
- Create is ONE transaction: user, profile and audit row commit together or not at all. The photo
  upload happens after the rows were flushed (so constraint violations never cost an upload) and
  before the commit; if anything fails from then on the transaction is rolled back and the
  uploaded object is deleted.
- The temporary password is generated with `secrets`, hashed with the normal password hasher, and
  returned to the caller exactly once. It is never logged, never written to the audit log, never
  stored in plaintext. `must_change_password` forces the artist to pick their own at first login.
- Attaching a profile to an existing buyer never touches their password or `must_change_password`.
"""
import asyncio
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import get_password_hash
from app.models.admin_audit_log import AdminAuditLog
from app.models.artist_application import ApplicationStatus, ArtistApplication
from app.models.artist_profile import ArtistProfile
from app.models.artwork import Artwork
from app.models.refresh_token import RefreshToken
from app.models.user import ArtistStatus, User
from app.services import artist_avatar
from app.services.artist_tier import effective_tier
from app.services.slugs import generate_unique_slug
from app.services.storage import ImageStorage, storage_delete

ACTION_CREATED = "artist_created"
ACTION_ATTACHED = "artist_profile_attached"
ACTION_REISSUED = "temp_password_reissued"

# No 0/O/o, 1/l/I/i: the password is read off a screen and typed by someone else.
PASSWORD_ALPHABET = (
    "ABCDEFGHJKMNPQRSTUVWXYZ" "abcdefghjkmnpqrstuvwxyz" "23456789"
)
PASSWORD_LENGTH = 16

FORM_FIELDS = (
    "email", "full_name", "display_name", "primary_medium", "years_practising", "statement",
    "website_url", "instagram", "location",
)
MAX_YEARS = 100
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

HAS_PROFILE_MESSAGE = "This email already has an artist profile. Nothing was created."


class ArtistValidationError(Exception):
    """Carries {field: message} so the form can show each error next to its field."""

    def __init__(self, errors: dict[str, str]):
        self.errors = errors
        super().__init__("; ".join(errors.values()))


class ArtistRefusedError(Exception):
    """A rule blocked the request; the message is shown to the admin as-is."""


class ExistingAccountError(Exception):
    """The email belongs to a buyer without a profile: ask the admin to confirm attaching."""

    def __init__(self, user: User):
        self.user = user
        super().__init__("An account with this email already exists.")


@dataclass
class ArtistResult:
    user: User
    profile: ArtistProfile
    temporary_password: str | None  # None when attaching to an existing account
    created_account: bool


def generate_temporary_password() -> str:
    """16 random characters from an alphabet without look-alikes; always mixes upper, lower and
    digits."""
    while True:
        password = "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(PASSWORD_LENGTH))
        if (
            any(c.isupper() for c in password)
            and any(c.islower() for c in password)
            and any(c.isdigit() for c in password)
        ):
            return password


async def _hash(password: str) -> str:
    return await asyncio.to_thread(get_password_hash, password)


def _has_web_host(url: str) -> bool:
    if not url.lower().startswith("https://"):
        return False
    try:
        return bool(urlsplit(url).hostname)
    except ValueError:
        return False


def clean_artist_form(raw: dict) -> dict:
    """Validates the form and returns clean values, or raises ArtistValidationError."""
    def text(name: str) -> str | None:
        return (raw.get(name) or "").strip() or None

    errors: dict[str, str] = {}
    clean: dict = {}

    email = text("email")
    if not email:
        errors["email"] = "Enter the artist's email address."
    elif len(email) > 254 or not _EMAIL_RE.match(email):
        errors["email"] = "Enter a valid email address."
    clean["email"] = email.lower() if email else None

    for name, label, limit in (
        ("full_name", "full name", 200), ("display_name", "display name", 200),
        ("primary_medium", "primary medium", 200),
    ):
        value = text(name)
        if not value:
            errors[name] = f"Enter the artist's {label}."
        elif len(value) > limit:
            errors[name] = f"The {label} can be at most {limit} characters."
        clean[name] = value

    years = text("years_practising")
    clean["years_practising"] = None
    if years is not None:
        if not years.isdigit() or int(years) > MAX_YEARS:
            errors["years_practising"] = f"Enter a whole number from 0 to {MAX_YEARS}."
        else:
            clean["years_practising"] = int(years)

    website = text("website_url")
    if website is not None and (len(website) > 500 or not _has_web_host(website)):
        errors["website_url"] = "Enter a full web address starting with https://."
    clean["website_url"] = website

    for name, limit in (("statement", 5000), ("instagram", 100), ("location", 200)):
        value = text(name)
        if value is not None and len(value) > limit:
            errors[name] = f"This can be at most {limit} characters."
        clean[name] = value

    if errors:
        raise ArtistValidationError(errors)
    return clean


async def _find_user(db: AsyncSession, email: str) -> User | None:
    return (await db.execute(select(User).where(User.email == email))).scalars().first()


async def _has_profile(db: AsyncSession, user_id: uuid.UUID) -> bool:
    return (
        await db.execute(select(ArtistProfile.id).where(ArtistProfile.user_id == user_id))
    ).first() is not None


async def _check_attachable(db: AsyncSession, user: User) -> None:
    if await _has_profile(db, user.id):
        raise ArtistRefusedError(HAS_PROFILE_MESSAGE)
    if not user.is_active:
        raise ArtistRefusedError(
            "This account is deactivated. Reactivate it first, then add the artist profile."
        )
    open_application = (
        await db.execute(
            select(ArtistApplication.id).where(
                ArtistApplication.user_id == user.id,
                ArtistApplication.status.in_(
                    [ApplicationStatus.draft, ApplicationStatus.submitted, ApplicationStatus.under_review]
                ),
            )
        )
    ).first()
    if open_application is not None:
        raise ArtistRefusedError(
            "This account has an open artist application. Review it under Applications instead."
        )


def _audit(admin_id, admin_email: str, target: User, action: str) -> AdminAuditLog:
    # Who and what only. Never put credentials (or anything derived from them) in here.
    return AdminAuditLog(
        actor_id=admin_id, target_user_id=target.id, actor_email=admin_email,
        target_email=str(target.email), action=action,
    )


def _is_slug_conflict(exc: IntegrityError) -> bool:
    """True only for the unique constraint on artist_profiles.slug."""
    # asyncpg (behind SQLAlchemy's adapter) names the constraint; SQLite only names the column.
    constraint = getattr(exc.orig.__cause__, "constraint_name", None)
    return (
        constraint == "artist_profiles_slug_key"
        or str(exc.orig) == "UNIQUE constraint failed: artist_profiles.slug"
    )


async def _insert_profile(
    db: AsyncSession, user: User, clean: dict, new_user: bool
) -> ArtistProfile:
    """Adds `user` (if new) and a profile with a collision-safe slug, flushing both. Retries the
    slug if a concurrent request takes it between our SELECT and INSERT; any other integrity
    error propagates.

    The user is flushed before the profile is added: the models declare no relationship(), so
    SQLAlchemy would not order the two inserts and Postgres would reject the profile's FK.
    A failed attempt rolls back, which expires `user` when it is not new."""
    user_id = user.id
    for _ in range(3):
        slugs = {row[0] for row in (await db.execute(select(ArtistProfile.slug))).all()}
        profile = ArtistProfile(
            user_id=user_id, display_name=clean["display_name"],
            slug=generate_unique_slug(clean["display_name"], slugs),
            primary_medium=clean["primary_medium"], years_practising=clean["years_practising"],
            statement=clean["statement"], website_url=clean["website_url"],
            instagram=clean["instagram"], approved_at=datetime.now(timezone.utc),
        )
        try:
            if new_user:
                db.add(user)
                await db.flush()
            db.add(profile)
            await db.flush()
            return profile
        except IntegrityError as exc:
            await db.rollback()
            # Lost a race for the email (new account) or for this user's one profile?
            if new_user:
                existing = await _find_user(db, clean["email"])
                if existing is not None:
                    if await _has_profile(db, existing.id):
                        raise ArtistRefusedError(HAS_PROFILE_MESSAGE)
                    raise ExistingAccountError(existing)
            elif await _has_profile(db, user_id):
                raise ArtistRefusedError(HAS_PROFILE_MESSAGE)
            if not _is_slug_conflict(exc):
                raise
    raise ArtistRefusedError("Could not allocate a unique profile address. Please try again.")


async def _finish(
    db: AsyncSession, storage: ImageStorage, user: User, photo: bytes | None, commit_extra
) -> None:
    """Uploads the photo (if any), sets avatar_url and commits; undoes the upload on failure."""
    uploaded = None
    try:
        if photo is not None:
            uploaded = await artist_avatar.upload_avatar(storage, photo)
            user.avatar_url = uploaded.url
        commit_extra()
        await db.commit()
    except BaseException:
        await db.rollback()
        if uploaded is not None:
            await artist_avatar.discard_uploaded_avatar(storage, uploaded)
        raise


async def create_artist(
    db: AsyncSession, storage: ImageStorage, admin: User, raw: dict, photo: bytes | None
) -> ArtistResult:
    """Creates user + profile (+ photo) in one transaction.

    Raises ArtistValidationError, ExistingAccountError (buyer: confirm to attach),
    ArtistRefusedError (already an artist), and the image/storage errors from
    `artist_avatar.upload_avatar`. Nothing is created on any of them.
    """
    admin_id, admin_email = admin.id, str(admin.email)
    clean = clean_artist_form(raw)

    existing = await _find_user(db, clean["email"])
    if existing is not None:
        if await _has_profile(db, existing.id):
            raise ArtistRefusedError(HAS_PROFILE_MESSAGE)
        raise ExistingAccountError(existing)

    password = generate_temporary_password()
    user = User(
        id=uuid.uuid4(), email=clean["email"], full_name=clean["full_name"],
        location=clean["location"], is_active=True, is_admin=False,
        artist_status=ArtistStatus.approved, must_change_password=True,
        password_hash=await _hash(password),
    )
    profile = await _insert_profile(db, user, clean, new_user=True)
    db.add(_audit(admin_id, admin_email, user, ACTION_CREATED))
    await _finish(db, storage, user, photo, lambda: None)
    return ArtistResult(user, profile, password, created_account=True)


async def attach_artist_profile(
    db: AsyncSession, storage: ImageStorage, admin: User, raw: dict, photo: bytes | None
) -> ArtistResult:
    """Confirmed step for an existing buyer: adds an approved profile, keeps their password.
    Their name and location are kept; the photo is replaced only if one is supplied."""
    admin_id, admin_email = admin.id, str(admin.email)
    clean = clean_artist_form(raw)

    user = (
        await db.execute(select(User).where(User.email == clean["email"]).with_for_update())
    ).scalars().first()
    if user is None:
        raise ArtistRefusedError("No account with this email exists. Use Add artist instead.")
    await _check_attachable(db, user)

    user_id, previous_avatar = user.id, user.avatar_url
    profile = await _insert_profile(db, user, clean, new_user=False)
    # _insert_profile may have rolled back and expired `user`; reload before changing it.
    user = (await db.execute(select(User).where(User.id == user_id))).scalars().one()
    user.artist_status = ArtistStatus.approved
    if not user.location and clean["location"]:
        user.location = clean["location"]
    db.add(_audit(admin_id, admin_email, user, ACTION_ATTACHED))
    await _finish(db, storage, user, photo, lambda: None)

    if photo is not None:
        old_key = artist_avatar.owned_avatar_key(storage, previous_avatar)
        if old_key and old_key != artist_avatar.owned_avatar_key(storage, user.avatar_url):
            try:
                await storage_delete(storage, old_key)
            except Exception:
                pass  # the previous photo is only an orphan now; the new one is already live
    return ArtistResult(user, profile, None, created_account=False)


async def reissue_temporary_password(
    db: AsyncSession, admin: User, user_id: uuid.UUID
) -> tuple[User, str]:
    """New random password for an artist account: forces a change at next login and revokes every
    refresh token. This is the recovery path until forgot-password exists."""
    admin_id, admin_email = admin.id, str(admin.email)
    user = (
        await db.execute(
            select(User).where(User.id == user_id).with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()
    if user is None:
        raise ArtistRefusedError("User not found.")
    if user.id == admin_id:
        raise ArtistRefusedError("You can't reissue your own password. Change it from your account.")
    if not await _has_profile(db, user.id):
        raise ArtistRefusedError("Only artist accounts can be issued a temporary password.")
    if not user.is_active:
        raise ArtistRefusedError("This account is deactivated. Reactivate it first.")

    password = generate_temporary_password()
    user.password_hash = await _hash(password)
    user.must_change_password = True
    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=func.now(), revoked_reason="password_reissued")
    )
    db.add(_audit(admin_id, admin_email, user, ACTION_REISSUED))
    try:
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    return user, password


async def list_artists(db: AsyncSession) -> list[dict]:
    """Artist profiles with the account details the list page needs, newest first."""
    counts = (
        select(Artwork.artist_id, func.count().label("n"))
        .where(Artwork.deleted_at.is_(None)).group_by(Artwork.artist_id).subquery()
    )
    rows = (
        await db.execute(
            select(ArtistProfile, User, func.coalesce(counts.c.n, 0))
            .join(User, User.id == ArtistProfile.user_id)
            .outerjoin(counts, counts.c.artist_id == ArtistProfile.id)
            .order_by(ArtistProfile.created_at.desc(), ArtistProfile.id)
        )
    ).all()
    return [
        {
            "profile": p, "user": u, "artwork_count": n,
            "tier": effective_tier(p.years_practising, p.tier_override),
        }
        for p, u, n in rows
    ]
