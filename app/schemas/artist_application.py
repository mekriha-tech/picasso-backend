import uuid
from datetime import datetime
import re

from pydantic import BaseModel, StrictBool, field_validator

from app.services.phone import normalize_indian_mobile

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class ApplicationWorkIn(BaseModel):
    title: str
    # Optional when the slot already holds an uploaded photo (omit it to keep that photo).
    image_url: str | None = None
    year: int | None = None
    medium: str | None = None
    dimensions: str | None = None


class ApplicationWorkOut(BaseModel):
    slot_index: int
    title: str
    year: int | None
    medium: str | None
    dimensions: str | None
    image_url: str
    preview_url: str | None = None


class ArtistApplicationIn(BaseModel):
    full_name: str
    phone: str | None = None  # required to submit; validated and normalised to +91XXXXXXXXXX here
    contact_email: str | None = None  # defaults to the account email
    location: str | None = None
    primary_medium: str | None = None
    years_practising: int | None = None
    website_url: str | None = None
    instagram: str | None = None
    statement: str | None = None

    @field_validator("full_name", mode="before")
    @classmethod
    def _full_name(cls, v):
        return " ".join(v.split()) if isinstance(v, str) else v

    @field_validator("location", "primary_medium", "phone", "contact_email", mode="before")
    @classmethod
    def _blank_is_none(cls, v):
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v

    @field_validator("phone")
    @classmethod
    def _phone(cls, v):
        return normalize_indian_mobile(v) if v is not None else None

    @field_validator("contact_email")
    @classmethod
    def _contact_email(cls, v):
        if v is not None and (len(v) > 254 or not _EMAIL_RE.match(v)):
            raise ValueError("Enter a valid email address")
        return v


class LicenceAcceptanceIn(BaseModel):
    """Optional body of the two submit endpoints (application, artwork). Send `true` only when the
    artist ticked "These works are my own and I give Canvico permission to display and promote
    them." A JSON string or number is rejected."""

    licence_accepted: StrictBool = False


class ArtistApplicationOut(BaseModel):
    id: uuid.UUID
    status: str
    full_name: str
    phone: str | None
    contact_email: str | None
    location: str | None
    primary_medium: str | None
    years_practising: int | None
    website_url: str | None
    instagram: str | None
    statement: str | None
    submitted_at: datetime | None
    reviewed_at: datetime | None
    rejection_reason: str | None
    licence_accepted_at: datetime | None = None
    licence_terms_version: str | None = None
    works: list[ApplicationWorkOut]


class ArtistApplicationAdminOut(ArtistApplicationOut):
    user_id: uuid.UUID
    applicant_email: str


class RejectRequest(BaseModel):
    reason: str
