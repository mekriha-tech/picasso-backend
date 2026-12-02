from pydantic import BaseModel


class ArtistProfileOut(BaseModel):
    display_name: str
    slug: str
    primary_medium: str
    years_practising: int | None
    statement: str | None
    website_url: str | None
    instagram: str | None
    location: str | None
    avatar_url: str | None
    cover_image_url: str | None


class ArtistProfileUpdate(BaseModel):
    """Partial update: only the keys sent are changed. `slug` (and any other unknown key) is
    ignored. A null or blank optional field clears it."""

    display_name: str | None = None
    primary_medium: str | None = None
    years_practising: int | None = None
    statement: str | None = None
    website_url: str | None = None
    instagram: str | None = None
    location: str | None = None


class AvatarOut(BaseModel):
    avatar_url: str
