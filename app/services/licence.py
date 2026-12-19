"""Artist licence acceptance (issue #108).

The artist ticks "These works are my own and I give Canvico permission to display and promote
them." once, when submitting an application or an artwork. We store when and under which terms
version, on the application and (copied on approval) on the artist profile.

Enforcement is a switch (settings.LICENCE_ACCEPTANCE_REQUIRED, off by default) so the frontend
checkbox can ship before the backend starts demanding it. Bump LICENCE_TERMS_VERSION when the
wording of the terms changes; every artist is then asked once more (when enforcement is on).
"""
from datetime import datetime, timezone

from app.core.config import settings

LICENCE_TERMS_VERSION = "2026-12-19"
LICENCE_STATEMENT = (
    "These works are my own and I give Canvico permission to display and promote them."
)
# User-facing validation copy; fixed, reused verbatim by the frontend.
LICENCE_REQUIRED_MESSAGE = (
    "Confirm that these works are your own and that you give Canvico permission to display "
    "and promote them."
)


class LicenceRequiredError(Exception):
    """The artist has not accepted the current terms version. `errors` is the 422 detail."""

    def __init__(self):
        super().__init__(LICENCE_REQUIRED_MESSAGE)
        self.errors = {"licence_accepted": [LICENCE_REQUIRED_MESSAGE]}


def is_accepted(holder) -> bool:
    """True when `holder` (profile or application) accepted the CURRENT terms version."""
    return (
        holder.licence_accepted_at is not None
        and holder.licence_terms_version == LICENCE_TERMS_VERSION
    )


def record_acceptance(holder) -> None:
    holder.licence_accepted_at = datetime.now(timezone.utc)
    holder.licence_terms_version = LICENCE_TERMS_VERSION


def is_missing(holder, ticked: bool) -> bool:
    """True when enforcement is on and neither a stored acceptance nor this request's tick
    covers the current terms version."""
    return settings.LICENCE_ACCEPTANCE_REQUIRED and not ticked and not is_accepted(holder)


def apply_acceptance(holder, ticked: bool) -> None:
    """Records a tick (once per terms version) and enforces it when the switch is on. Does not
    commit: the caller does, together with its own change. Raises LicenceRequiredError."""
    if is_missing(holder, ticked):
        raise LicenceRequiredError()
    if ticked and not is_accepted(holder):
        record_acceptance(holder)
