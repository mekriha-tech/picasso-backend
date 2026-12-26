"""In-memory ImageStorage for tests: no network, no credentials."""
from app.services.storage import StorageError, StorageTooLargeError


class InMemoryStorage:
    configured = True
    private_configured = True

    def __init__(
        self, key_prefix="staging", base="https://cdn.example.test", fail_put_after=None,
        provider="r2",
    ):
        self.provider = provider
        self.identity = f"store:{base}"
        self.key_prefix = key_prefix
        self.base = base
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.deleted: list[str] = []
        self.fail_put_after = fail_put_after  # fail the Nth put (0-based) to test cleanup
        self.private_objects: dict[str, tuple[bytes, str]] = {}  # originals; never public
        self.fail_private = self.fail_private_delete = False
        self.private_limit: int | None = None
        self.private_max_bytes: int | None = None  # the provider's per-file limit

    def put_private(self, key, data, content_type):
        if self.private_limit is not None and len(data) > self.private_limit:
            raise StorageTooLargeError(
                "Image is too large to store. Image storage accepts files up to 10 MB."
            )
        if self.fail_private:
            raise StorageError("Could not store the image.")
        self.private_objects[key] = (data, content_type)

    def open_private(self, key):
        if key not in self.private_objects:
            raise StorageError("Could not read the image from storage.")
        return iter([self.private_objects[key][0]])

    def delete_private(self, key):
        if self.fail_private_delete:
            raise StorageError("Could not delete the image from storage.")
        self.private_objects.pop(key, None)

    def owns_private(self, key):
        return key.startswith(f"{self.key_prefix}/originals/")

    def public_url(self, key):
        return f"{self.base}/{key}"

    def put(self, key, data, content_type):
        if self.fail_put_after is not None and len(self.objects) >= self.fail_put_after:
            raise StorageError("Could not store the image.")
        self.objects[key] = (data, content_type)
        return self.public_url(key)

    def delete(self, key):
        self.deleted.append(key)
        self.objects.pop(key, None)

    def owns(self, key, url):
        return key.startswith(f"{self.key_prefix}/") and url == self.public_url(key)


class FakePaymentProvider:
    """In-memory payment provider: no network, no credentials. Tests put the payments Razorpay
    would report into `payments` and may make either call fail with `create_error` /
    `fetch_error`."""

    key_id = "rzp_test_fake"
    secret = "fake-key-secret"

    def __init__(self, prefix="order_FAKE"):
        self.prefix = prefix
        self.orders: list[dict] = []
        self.payments: dict = {}
        self.create_error: Exception | None = None
        self.fetch_error: Exception | None = None
        self.create_calls = 0

    async def create_order(self, *, amount_paise, receipt, notes):
        from app.services.payment_provider import ProviderOrder

        self.create_calls += 1
        if self.create_error is not None:
            raise self.create_error
        order = ProviderOrder(id=f"{self.prefix}{len(self.orders) + 1:04d}", amount=amount_paise, currency="INR")
        self.orders.append({"id": order.id, "amount": amount_paise, "receipt": receipt, "notes": notes})
        return order

    async def fetch_payment(self, payment_id):
        from app.services.payment_provider import ProviderPaymentNotFoundError

        if self.fetch_error is not None:
            raise self.fetch_error
        if payment_id not in self.payments:
            raise ProviderPaymentNotFoundError("unknown")
        return self.payments[payment_id]

    def verify_checkout_signature(self, *, order_id, payment_id, signature):
        from app.services.payment_provider import checkout_signature_valid

        return checkout_signature_valid(self.secret, order_id, payment_id, signature)

    def sign(self, order_id, payment_id):
        from app.services.payment_provider import hmac_sha256_hex

        return hmac_sha256_hex(self.secret, f"{order_id}|{payment_id}".encode())
