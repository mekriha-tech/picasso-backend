"""An approved artist's own profile (issue #41): read and edit.

`location` and the photo live on the user row, everything else on `artist_profiles`. The slug
never changes (public URLs and exhibition links depend on it), so it is not editable here.
Validation copy reuses PRD section 4.6 where it applies ("Tell us your primary medium.") and the
admin "Add artist" copy for the rest. Errors are collected per field and nothing is saved unless
every supplied field is valid.
"""
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.artist_profile import ArtistProfile
from app.models.user import User
from app.services.artist_tier import effective_tier
from app.services.artist_admin import MAX_YEARS, _has_web_host

PRIMARY_MEDIUM_REQUIRED = "Tell us your primary medium."  # PRD 4.6, verbatim
DISPLAY_NAME_REQUIRED = "Tell us your display name."
WEBSITE_INVALID = "Enter a full web address starting with https://."
YEARS_INVALID = f"Enter a whole number from 0 to {MAX_YEARS}."

EDITABLE_FIELDS = (
    "display_name", "primary_medium", "years_practising", "statement", "website_url",
    "instagram", "location",
)
_REQUIRED = {"display_name": ("display name", DISPLAY_NAME_REQUIRED, 200),
             "primary_medium": ("primary medium", PRIMARY_MEDIUM_REQUIRED, 200)}
_OPTIONAL_LIMITS = {"statement": 5000, "instagram": 100, "location": 200}


class ProfileValidationError(Exception):
    """`errors` is {field: [message]}, the shape PRD 4.6 uses for 422 bodies."""

    def __init__(self, errors: dict[str, list[str]]):
        self.errors = errors
        super().__init__("; ".join(m for ms in errors.values() for m in ms))


def profile_view(user: User, profile: ArtistProfile) -> dict:
    return {
        "display_name": profile.display_name,
        "slug": profile.slug,
        "primary_medium": profile.primary_medium,
        "years_practising": profile.years_practising,
        "statement": profile.statement,
        "website_url": profile.website_url,
        "instagram": profile.instagram,
        "location": user.location,
        "avatar_url": user.avatar_url,
        "cover_image_url": profile.cover_image_url,
        "tier": effective_tier(profile.years_practising, profile.tier_override),
    }


def clean_profile_update(changes: dict) -> dict:
    """Validates the supplied fields only (PATCH semantics). Unknown keys, such as `slug`, are
    dropped. Optional text fields: null or blank clears. Raises ProfileValidationError."""
    errors: dict[str, list[str]] = {}
    clean: dict = {}
    for name, value in changes.items():
        if name not in EDITABLE_FIELDS:
            continue
        if name in _REQUIRED:
            label, required_msg, limit = _REQUIRED[name]
            text = (value or "").strip()
            if not text:
                errors[name] = [required_msg]
            elif len(text) > limit:
                errors[name] = [f"The {label} can be at most {limit} characters."]
            else:
                clean[name] = text
        elif name == "years_practising":
            if value is None:
                clean[name] = None
            elif isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_YEARS:
                errors[name] = [YEARS_INVALID]
            else:
                clean[name] = value
        else:
            text = (value or "").strip() or None
            if name == "website_url":
                if text is not None and (len(text) > 500 or not _has_web_host(text)):
                    errors[name] = [WEBSITE_INVALID]
                    continue
            elif text is not None and len(text) > _OPTIONAL_LIMITS[name]:
                errors[name] = [f"This can be at most {_OPTIONAL_LIMITS[name]} characters."]
                continue
            clean[name] = text
    if errors:
        raise ProfileValidationError(errors)
    return clean


async def update_profile(
    db: AsyncSession, user: User, profile: ArtistProfile, changes: dict
) -> dict:
    """Applies a validated partial update to the caller's own profile and commits."""
    clean = clean_profile_update(changes)
    if "location" in clean:
        user.location = clean.pop("location")
    for name, value in clean.items():
        setattr(profile, name, value)
    try:
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    return profile_view(user, profile)
