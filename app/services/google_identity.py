"""Verifies Google Identity Services ID tokens (issue #43).

The verifier is handed to the route as a dependency (`get_google_verifier`) so tests can swap in a
fake; nothing else in the app talks to Google.
"""
import asyncio
from dataclasses import dataclass
from functools import partial
from typing import Awaitable, Callable

from google.auth import exceptions as google_exceptions
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token

from app.core.config import settings

CERT_FETCH_TIMEOUT_SECONDS = 10  # google-auth's own default is 120
CLOCK_SKEW_SECONDS = 10


@dataclass(frozen=True)
class GoogleIdentity:
    """Claims from a verified token. `email` is always one Google marked as verified."""

    email: str
    name: str | None
    picture: str | None
    # `iat` claim (epoch seconds). The verifier always sets it; None only in hand-built identities.
    issued_at: int | None = None


class GoogleTokenError(Exception):
    """The token is not an acceptable proof of identity."""


class GoogleUnavailableError(Exception):
    """Google's public keys could not be fetched."""


GoogleVerifier = Callable[[str], Awaitable[GoogleIdentity]]


def _new_transport():
    # One per verification: requests sessions are not guaranteed thread-safe.
    return google_requests.Request()


def _verify_sync(token: str, client_id: str) -> GoogleIdentity:
    transport = partial(_new_transport(), timeout=CERT_FETCH_TIMEOUT_SECONDS)
    try:
        # Checks signature, audience, issuer, iat and exp.
        claims = google_id_token.verify_oauth2_token(
            token, transport, audience=client_id, clock_skew_in_seconds=CLOCK_SKEW_SECONDS
        )
    except google_exceptions.TransportError as exc:
        raise GoogleUnavailableError("Could not fetch Google's public keys") from exc
    except (google_exceptions.GoogleAuthError, ValueError, TypeError, KeyError, AttributeError) as exc:
        # The last three cover structurally broken tokens that google-auth does not wrap.
        raise GoogleTokenError("Invalid Google ID token") from exc

    email = claims.get("email")
    if claims.get("email_verified") is not True or not isinstance(email, str) or not email:
        raise GoogleTokenError("Google has not verified this email address")
    # google-auth already requires iat, rejects one further in the future than the skew allowance
    # and rejects expired tokens; here it only has to be a real number to be usable for freshness.
    issued_at = claims.get("iat")
    if isinstance(issued_at, bool) or not isinstance(issued_at, int):
        raise GoogleTokenError("Google ID token has no usable issue time")
    name = claims.get("name")
    picture = claims.get("picture")
    return GoogleIdentity(
        email=email,
        name=(name.strip() or None) if isinstance(name, str) else None,
        picture=picture if isinstance(picture, str) and picture.startswith("https://") else None,
        issued_at=issued_at,
    )


def get_google_verifier() -> GoogleVerifier | None:
    """None while GOOGLE_CLIENT_ID is unset (the endpoint then answers 503)."""
    client_id = settings.GOOGLE_CLIENT_ID
    if not client_id:
        return None

    async def verify(token: str) -> GoogleIdentity:
        # Fetching keys and checking the signature both block, so keep them off the event loop.
        return await asyncio.to_thread(_verify_sync, token, client_id)

    return verify
