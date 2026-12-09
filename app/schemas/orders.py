import re
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

_MOBILE_RE = re.compile(r"^[6-9]\d{9}$")
_PINCODE_RE = re.compile(r"^\d{6}$")


def _clean(value: str) -> str:
    return " ".join(value.split())


class ShippingAddress(BaseModel):
    line1: str = Field(min_length=1, max_length=200)
    line2: str | None = Field(default=None, max_length=200)
    city: str = Field(min_length=1, max_length=100)
    state: str = Field(min_length=1, max_length=100)
    pincode: str
    country: Literal["IN"] = "IN"

    @field_validator("line1", "city", "state", mode="before")
    @classmethod
    def _strip_required(cls, v):
        return _clean(v) if isinstance(v, str) else v

    @field_validator("line2", mode="before")
    @classmethod
    def _strip_optional(cls, v):
        if isinstance(v, str):
            v = _clean(v)
            return v or None
        return v

    @field_validator("pincode", mode="before")
    @classmethod
    def _pincode(cls, v):
        v = v.strip() if isinstance(v, str) else v
        if not isinstance(v, str) or not _PINCODE_RE.match(v):
            raise ValueError("Enter a 6-digit pincode")
        return v


class PurchaseRequest(BaseModel):
    shipping_name: str = Field(min_length=1, max_length=120)
    shipping_phone: str
    shipping_address: ShippingAddress

    @field_validator("shipping_name", mode="before")
    @classmethod
    def _name(cls, v):
        return _clean(v) if isinstance(v, str) else v

    @field_validator("shipping_phone", mode="before")
    @classmethod
    def _phone(cls, v):
        """An Indian mobile, with or without +91 / 91 / 0, spaces or dashes. Stored as +91XXXXXXXXXX."""
        if isinstance(v, str):
            digits = re.sub(r"[\s\-()]", "", v)
            digits = digits[1:] if digits.startswith("+") else digits
            if digits.isdigit():
                for prefix in ("91", "0"):
                    if digits.startswith(prefix) and len(digits) > 10:
                        digits = digits[len(prefix):]
                        break
                if _MOBILE_RE.match(digits):
                    return "+91" + digits
        raise ValueError("Enter a valid 10-digit mobile number")


class PayRequest(BaseModel):
    razorpay_payment_id: str = Field(min_length=1, max_length=100)
    razorpay_order_id: str = Field(min_length=1, max_length=100)
    razorpay_signature: str = Field(min_length=1, max_length=200)


class OrderArtistOut(BaseModel):
    display_name: str | None


class OrderArtworkOut(BaseModel):
    id: uuid.UUID
    slug: str
    title: str
    primary_image_url: str | None
    artist_name: str | None  # same as artist.display_name
    artist: OrderArtistOut


class OrderOut(BaseModel):
    id: uuid.UUID
    order_number: str
    status: str
    source: str
    amount: str  # rupees, two decimals
    currency: str
    artwork: OrderArtworkOut
    shipping_name: str | None
    shipping_phone: str | None
    shipping_address: ShippingAddress | None
    payment_status: str | None
    payment_due_at: datetime | None
    paid_at: datetime | None
    fulfilled_at: datetime | None
    created_at: datetime


class OrderPage(BaseModel):
    items: list[OrderOut]
    next_cursor: str | None


class RazorpayCheckoutOut(BaseModel):
    key_id: str
    order_id: str
    amount: int  # integer paise, as Razorpay Checkout takes it
    currency: str


class PurchaseOut(BaseModel):
    order: OrderOut
    razorpay: RazorpayCheckoutOut


class PayOut(BaseModel):
    order: OrderOut
    # "paid": done. "pending": Razorpay could not be asked or has not captured yet; the webhook
    # will finish it (poll GET /me/orders/{id}).
    state: Literal["paid", "pending"]


class StudioOrderArtworkOut(BaseModel):
    id: uuid.UUID
    slug: str
    title: str
    primary_image_url: str | None


class StudioOrderOut(BaseModel):
    order_number: str
    status: str
    amount: str
    currency: str
    artwork: StudioOrderArtworkOut
    created_at: datetime
    paid_at: datetime | None
    fulfilled_at: datetime | None


class StudioOrderPage(BaseModel):
    items: list[StudioOrderOut]
    next_cursor: str | None


class WebhookAck(BaseModel):
    status: str
    outcome: str
