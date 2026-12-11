"""Admin: edit an existing artist's profile (issue #82).

Field rules and error copy are those of PATCH /me/artist-profile
(`artist_profile.clean_profile_update`); the photo goes through `artist_avatar`. The slug, the
account (email, full name), website and Instagram are never touched here.

`seen` identifies what the admin was looking at: a hash of exactly the values this form can
overwrite. If the artist (or another admin) changed any of them meanwhile, nothing is saved.
Unrelated writes (a login, a website change) do not make the form stale.
"""
import hashlib
import json
import re
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin_audit_log import AdminAuditLog
from app.models.artist_profile import ArtistProfile
from app.models.user import User
from app.services import artist_avatar
from app.services.artist_profile import clean_profile_update
from app.services.storage import ImageStorage

TEXT_FIELDS = (
    "display_name", "primary_medium", "years_practising", "statement", "location",
)
ACTION_EDITED = "artist_profile_edited"
PHOTO_REPLACED = "photo"
PHOTO_REMOVED = "photo_removed"

STALE = (
    "This profile changed while you were editing (the artist or another admin saved it). "
    "Nothing was saved."
)
PHOTO_CONFLICT = "Choose a new photo or remove the current one, not both."


class ArtistNotFoundError(Exception):
    pass


class StaleProfileError(Exception):
    def __init__(self):
        super().__init__(STALE)


class PhotoChoiceError(Exception):
    def __init__(self):
        super().__init__(PHOTO_CONFLICT)


async def get_artist(
    db: AsyncSession, profile_id: uuid.UUID, *, lock: bool = False
) -> tuple[ArtistProfile, User]:
    """Fresh (profile, user). `lock` row-locks both for the rest of the transaction."""
    query = (
        select(ArtistProfile, User)
        .join(User, User.id == ArtistProfile.user_id)
        .where(ArtistProfile.id == profile_id)
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update()
    row = (await db.execute(query)).first()
    if row is None:
        raise ArtistNotFoundError()
    return row[0], row[1]


def _current(profile: ArtistProfile, user: User) -> dict:
    return {name: getattr(user if name == "location" else profile, name) for name in TEXT_FIELDS}


def _newlines(value):
    # Browsers submit textareas with CRLF, and "Add artist" stored them that way.
    return value.replace("\r\n", "\n") if isinstance(value, str) else value


def seen_token(profile: ArtistProfile, user: User) -> str:
    state = [*_current(profile, user).values(), user.avatar_url]
    return hashlib.sha256(json.dumps(state).encode()).hexdigest()


def form_values(profile: ArtistProfile, user: User) -> dict[str, str]:
    return {
        name: "" if value is None else str(value)
        for name, value in _current(profile, user).items()
    }


def _to_changes(raw: dict) -> dict:
    """Form strings to the types PATCH receives. Anything that is not a small whole number stays a
    string, so the shared rule rejects it with its own message."""
    changes = {name: _newlines(raw.get(name) or "") for name in TEXT_FIELDS}
    years = changes["years_practising"].strip()
    if not years:
        changes["years_practising"] = None
    elif re.fullmatch(r"[0-9]{1,4}", years):
        changes["years_practising"] = int(years)
    return changes


async def update_artist(
    db: AsyncSession,
    storage: ImageStorage,
    admin: User,
    profile_id: uuid.UUID,
    raw: dict,
    *,
    seen: str,
    photo: bytes | None = None,
    remove_photo: bool = False,
) -> list[str]:
    """Saves what differs from the stored profile, with one audit row, and returns the names of
    the changed fields (empty: nothing to do, nothing written).

    Raises ArtistNotFoundError, StaleProfileError, ProfileValidationError, PhotoChoiceError and
    the image/storage errors of `artist_avatar.upload_avatar`. Nothing is saved on any of them,
    and an uploaded photo is removed again if the commit fails.
    """
    admin_id, admin_email = admin.id, str(admin.email)
    uploaded = None
    try:
        profile, user = await get_artist(db, profile_id, lock=True)
        if seen != seen_token(profile, user):
            raise StaleProfileError()
        clean = clean_profile_update(_to_changes(raw))
        if photo is not None and remove_photo:
            raise PhotoChoiceError()

        current = _current(profile, user)
        changed = [name for name in TEXT_FIELDS if clean[name] != _newlines(current[name])]
        for name in changed:
            setattr(user if name == "location" else profile, name, clean[name])

        previous_avatar = user.avatar_url
        if photo is not None:
            uploaded = await artist_avatar.upload_avatar(storage, photo)
            user.avatar_url = uploaded.url
            changed.append(PHOTO_REPLACED)
        elif remove_photo and previous_avatar:
            user.avatar_url = None
            changed.append(PHOTO_REMOVED)

        if not changed:
            await db.rollback()
            return []
        db.add(
            AdminAuditLog(
                actor_id=admin_id, target_user_id=user.id, actor_email=admin_email,
                target_email=str(user.email),
                # Field names only: never the values.
                action=f"{ACTION_EDITED}: {', '.join(changed)}",
            )
        )
        current_avatar = user.avatar_url
        await db.commit()
    except BaseException:
        await db.rollback()
        if uploaded is not None:
            await artist_avatar.discard_uploaded_avatar(storage, uploaded)
        raise
    await artist_avatar.delete_replaced_avatar(storage, previous_avatar, current_avatar)
    return changed
