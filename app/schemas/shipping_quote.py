"""Request and response shapes for overseas shipping quotes (issue #102)."""
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, StrictBool, field_validator

from app.services.phone import normalize_international_phone

# ISO 3166-1 alpha-2 officially assigned codes, plus XK (Kosovo, user-assigned but in common use).
ISO_COUNTRIES = frozenset("""
AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS
BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE
EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM
HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC
LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA
NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW
SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO
TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS XK YE YT ZA ZM ZW
""".split())

INDIA_NOT_QUOTED = "Choose a country outside India. Buyers in India can check out directly."
INVALID_COUNTRY = "Enter a valid two-letter country code"


def _clean(value):
    """Single-spaced; NUL removed (Postgres cannot store it)."""
    return " ".join(value.replace("\x00", "").split()) if isinstance(value, str) else value


class QuoteAddressIn(BaseModel):
    line1: str = Field(min_length=1, max_length=200)
    line2: str | None = Field(default=None, max_length=200)
    city: str = Field(min_length=1, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    postal_code: str | None = Field(default=None, max_length=20)
    country: str

    @field_validator("line1", "city", mode="before")
    @classmethod
    def _required(cls, v):
        return _clean(v)

    @field_validator("line2", "state", "postal_code", mode="before")
    @classmethod
    def _optional(cls, v):
        v = _clean(v)
        return v or None

    @field_validator("country", mode="before")
    @classmethod
    def _country(cls, v):
        v = v.strip().upper() if isinstance(v, str) else v
        if v == "IN":
            raise ValueError(INDIA_NOT_QUOTED)
        if v not in ISO_COUNTRIES:
            raise ValueError(INVALID_COUNTRY)
        return v


class ShippingQuoteIn(BaseModel):
    artwork_id: uuid.UUID
    shipping_name: str = Field(min_length=1, max_length=120)
    shipping_phone: str
    address: QuoteAddressIn

    @field_validator("shipping_name", mode="before")
    @classmethod
    def _name(cls, v):
        return _clean(v)

    @field_validator("shipping_phone", mode="before")
    @classmethod
    def _phone(cls, v):
        return normalize_international_phone(v)


class QuoteOrderIn(BaseModel):
    # No price field: the amounts come from the stored quote. Unknown fields are ignored.
    accept_duties: StrictBool = False


class QuoteAddressOut(BaseModel):
    line1: str
    line2: str | None
    city: str
    state: str | None
    postal_code: str | None
    country: str


class QuoteArtistOut(BaseModel):
    display_name: str | None


class QuoteArtworkOut(BaseModel):
    id: uuid.UUID
    slug: str
    title: str
    primary_image_url: str | None
    artist_name: str | None
    artist: QuoteArtistOut


class ShippingQuoteOut(BaseModel):
    id: uuid.UUID
    status: Literal["requested", "quoted", "declined", "expired", "closed", "paid", "cancelled"]
    artwork: QuoteArtworkOut
    shipping_name: str
    shipping_phone: str
    address: QuoteAddressOut
    currency: str
    # Rupees, two decimals. All null until the owner has quoted.
    artwork_price: str | None
    shipping_amount: str | None
    total: str | None
    note: str | None
    decline_reason: str | None
    quoted_at: datetime | None
    expires_at: datetime | None
    created_at: datetime
    order_id: uuid.UUID | None


class ShippingQuotePage(BaseModel):
    items: list[ShippingQuoteOut]
    next_cursor: str | None
