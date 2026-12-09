"""The payment provider behind an interface, and the Razorpay implementation.

Like the Google verifier, the provider is handed to routes as a dependency
(`get_payment_provider`), so tests swap in a fake and nothing else talks to Razorpay.

Money: Razorpay speaks integer paise. `to_paise` is the only conversion from our NUMERIC rupees,
exact Decimal arithmetic. Response bodies are parsed with floats turned into Decimal and then
refused, so a float never reaches a calculation.
"""
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

import httpx

from app.core.config import settings

PROVIDER_NAME = "razorpay"
CURRENCY = "INR"
API_BASE = "https://api.razorpay.com/v1"
# Connect fast, but give Razorpay a few seconds to answer. Nothing is held in the database while
# we wait (see services/orders.py).
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
PAYMENT_ID_RE = re.compile(r"^pay_[A-Za-z0-9]{1,64}$")
ORDER_ID_RE = re.compile(r"^order_[A-Za-z0-9]{1,64}$")
_CENT = Decimal("0.01")


def to_paise(amount: Decimal) -> int:
    """Rupees to integer paise, exactly. Refuses anything that is not a positive amount with at
    most two decimals (it never rounds money silently)."""
    if not isinstance(amount, Decimal):
        raise TypeError("amount must be a Decimal")
    if not amount.is_finite() or amount <= 0 or amount != amount.quantize(_CENT):
        raise ValueError("amount must be positive with at most two decimals")
    return int(amount.quantize(_CENT) * 100)


def paise_to_rupees(paise: int) -> Decimal:
    return (Decimal(paise) / 100).quantize(_CENT)


def hmac_sha256_hex(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def signatures_match(expected_hex: str, given: str | None) -> bool:
    if not given:
        return False
    return hmac.compare_digest(expected_hex.encode(), given.strip().encode())


def checkout_signature_valid(secret: str, order_id: str, payment_id: str, signature: str) -> bool:
    """Razorpay Checkout signs `order_id|payment_id` with the key secret (HMAC-SHA256, hex)."""
    return signatures_match(hmac_sha256_hex(secret, f"{order_id}|{payment_id}".encode()), signature)


def webhook_signature_valid(secret: str, raw_body: bytes, signature: str | None) -> bool:
    """`X-Razorpay-Signature` is HMAC-SHA256 (hex) of the raw request body with the webhook secret."""
    return signatures_match(hmac_sha256_hex(secret, raw_body), signature)


class ProviderUnavailableError(Exception):
    """Timeout, network error or a 5xx: nothing is known about the outcome."""


class ProviderRejectedError(Exception):
    """The provider answered and refused (a 4xx or an answer that does not make sense)."""


class ProviderPaymentNotFoundError(ProviderRejectedError):
    pass


@dataclass(frozen=True)
class ProviderOrder:
    id: str
    amount: int  # paise
    currency: str


@dataclass(frozen=True)
class ProviderPayment:
    id: str
    order_id: str | None
    status: str  # created | authorized | captured | refunded | failed
    amount: int  # paise
    currency: str


class PaymentProvider(Protocol):
    key_id: str

    async def create_order(
        self, *, amount_paise: int, receipt: str, notes: dict[str, str]
    ) -> ProviderOrder: ...

    async def fetch_payment(self, payment_id: str) -> ProviderPayment: ...

    def verify_checkout_signature(
        self, *, order_id: str, payment_id: str, signature: str
    ) -> bool: ...


def parse_json(content: bytes) -> Any:
    """Floats become Decimal so that no float is ever produced; callers insist on integers for
    amounts."""
    return json.loads(content, parse_float=Decimal)


def paise_int(value: Any) -> int | None:
    """An amount from Razorpay: an integer number of paise, or None for anything else."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


class RazorpayProvider:
    def __init__(self, key_id: str, key_secret: str, *, transport: httpx.AsyncBaseTransport | None = None):
        self.key_id = key_id
        self._secret = key_secret
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=API_BASE, auth=(self.key_id, self._secret), timeout=TIMEOUT,
            transport=self._transport,
        )

    async def _call(self, method: str, path: str, **kwargs) -> dict:
        try:
            async with self._client() as client:
                response = await client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            # The message of an httpx error can carry the URL but never the credentials.
            raise ProviderUnavailableError(type(exc).__name__) from exc
        if response.status_code >= 500 or response.status_code == 429:
            raise ProviderUnavailableError(f"HTTP {response.status_code}")
        if response.status_code == 404:
            raise ProviderPaymentNotFoundError("not found")
        if response.status_code >= 400:
            raise ProviderRejectedError(f"HTTP {response.status_code}")
        try:
            body = parse_json(response.content)
        except ValueError as exc:
            raise ProviderUnavailableError("unreadable response") from exc
        if not isinstance(body, dict):
            raise ProviderUnavailableError("unexpected response")
        return body

    async def create_order(
        self, *, amount_paise: int, receipt: str, notes: dict[str, str]
    ) -> ProviderOrder:
        body = await self._call(
            "POST", "/orders",
            json={"amount": amount_paise, "currency": CURRENCY, "receipt": receipt, "notes": notes},
        )
        amount, order_id = paise_int(body.get("amount")), body.get("id")
        if amount is None or not isinstance(order_id, str) or not ORDER_ID_RE.match(order_id):
            raise ProviderRejectedError("unexpected order response")
        return ProviderOrder(id=order_id, amount=amount, currency=str(body.get("currency")))

    async def fetch_payment(self, payment_id: str) -> ProviderPayment:
        if not PAYMENT_ID_RE.match(payment_id):
            raise ProviderPaymentNotFoundError("malformed payment id")
        body = await self._call("GET", f"/payments/{payment_id}")
        amount = paise_int(body.get("amount"))
        if amount is None or body.get("id") != payment_id:
            raise ProviderRejectedError("unexpected payment response")
        order_id = body.get("order_id")
        return ProviderPayment(
            id=payment_id,
            order_id=order_id if isinstance(order_id, str) else None,
            status=str(body.get("status")),
            amount=amount,
            currency=str(body.get("currency")),
        )

    def verify_checkout_signature(self, *, order_id: str, payment_id: str, signature: str) -> bool:
        return checkout_signature_valid(self._secret, order_id, payment_id, signature)


def get_payment_provider() -> PaymentProvider | None:
    """None while the key pair is unset (purchase then answers 503 and reserves nothing)."""
    if not settings.RAZORPAY_KEY_ID or not settings.RAZORPAY_KEY_SECRET:
        return None
    return RazorpayProvider(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET)


def get_webhook_secret() -> str | None:
    return settings.RAZORPAY_WEBHOOK_SECRET or None
