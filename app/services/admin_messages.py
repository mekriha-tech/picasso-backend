"""Messages an admin sends to users from the panel (issue #100).

A send writes, in one transaction, the history row, one notification per recipient (through
app.services.notifications, so future delivery channels apply) and an audit row. The history
row's primary key is the send token from the preview page: it is inserted first, so a double
submit, a refresh or two parallel requests send at most once.
"""
import math
import re
import uuid
from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin_audit_log import AdminAuditLog
from app.models.admin_message import AUDIENCES, AdminMessage
from app.models.artist_profile import ArtistProfile
from app.models.user import User
from app.services import notifications as notifications_service
from app.services.user_admin import _like_escape

MAX_TITLE_LENGTH = 100
MAX_BODY_LENGTH = 500
MAX_LINK_LENGTH = 500
MAX_SELECTED = 500
SEARCH_LIMIT = 25
PAGE_SIZE = 25

AUDIENCE_LABELS = {
    "everyone": "Everyone",
    "artists": "Artists",
    "collectors": "Collectors",
    "selected": "Picked users",
}

# Fixed admin-facing copy.
TITLE_REQUIRED = "Enter a title."
TITLE_TOO_LONG = f"The title can be at most {MAX_TITLE_LENGTH} characters."
BODY_REQUIRED = "Enter a message."
BODY_TOO_LONG = f"The message can be at most {MAX_BODY_LENGTH} characters."
LINK_INVALID = (
    'The link must be a page on canvico.com that starts with a single "/", for example '
    "/explore. Leave it empty for no link."
)
LINK_TOO_LONG = f"The link can be at most {MAX_LINK_LENGTH} characters."
AUDIENCE_REQUIRED = "Choose who to send to."
NONE_PICKED = "Pick at least one user."
TOO_MANY_PICKED = f"Pick at most {MAX_SELECTED} users, or send to a group."
NO_RECIPIENTS = "There are no active users in that selection."
NO_SEND_ID = "Preview the message again before sending."
ALREADY_SENT = "This message was already sent. Nothing was sent again."
NOT_AVAILABLE = "That account is deactivated or does not exist, so nobody was picked."

# RFC 3986 characters only: no whitespace, control characters, backslashes or non-ASCII, all of
# which browsers may strip or rewrite into "//another-host".
_LINK_CHARS = re.compile(r"/[A-Za-z0-9\-._~!$&'()*+,;=:@%/?#\[\]]*")


class MessageError(Exception):
    """A refusal; the message is shown to the admin as-is."""


class AlreadySentError(MessageError):
    def __init__(self):
        super().__init__(ALREADY_SENT)


@dataclass
class Draft:
    title: str
    body: str
    link_url: str | None
    audience: str
    user_ids: list[uuid.UUID]  # only for audience "selected"


def parse_ids(values: list[str]) -> list[uuid.UUID]:
    """Unique ids in the order given; anything that is not a UUID is dropped."""
    ids = {}
    for value in values:
        try:
            ids[uuid.UUID(value)] = None
        except ValueError:
            continue
    return list(ids)


def _clean(value: str) -> str:
    """A textarea's CRLF counts as one character; Postgres cannot store NUL."""
    return value.replace("\r\n", "\n").replace("\x00", "").strip()


def _link(value: str) -> str | None:
    """An internal app path, or None when left empty."""
    link = value.strip()
    if not link:
        return None
    if len(link) > MAX_LINK_LENGTH:
        raise MessageError(LINK_TOO_LONG)
    path = re.split(r"[?#]", link, maxsplit=1)[0].lower()
    if (
        link == "/"  # the notifications page does not follow it
        or not _LINK_CHARS.fullmatch(link)
        or "//" in path
        or "%2f" in path
        or "%5c" in path
        or any(part.replace("%2e", ".") in (".", "..") for part in path.split("/"))
    ):
        raise MessageError(LINK_INVALID)
    return link


def validate(
    *, title: str, body: str, link: str, audience: str, user_ids: list[str]
) -> Draft:
    title = " ".join(_clean(title).split())
    body = _clean(body)
    if not title:
        raise MessageError(TITLE_REQUIRED)
    if len(title) > MAX_TITLE_LENGTH:
        raise MessageError(TITLE_TOO_LONG)
    if not body:
        raise MessageError(BODY_REQUIRED)
    if len(body) > MAX_BODY_LENGTH:
        raise MessageError(BODY_TOO_LONG)
    link_url = _link(link)
    if audience not in AUDIENCES:
        raise MessageError(AUDIENCE_REQUIRED)
    ids: list[uuid.UUID] = []
    if audience == "selected":
        ids = parse_ids(user_ids)
        if not ids:
            raise MessageError(NONE_PICKED)
        if len(ids) > MAX_SELECTED:
            raise MessageError(TOO_MANY_PICKED)
    return Draft(title, body, link_url, audience, ids)


async def recipients(db: AsyncSession, draft: Draft) -> list[User]:
    """Active accounts only, in a stable order."""
    query = select(User).where(User.is_active.is_(True))
    has_profile = User.id.in_(select(ArtistProfile.user_id))
    if draft.audience == "artists":
        query = query.where(has_profile)
    elif draft.audience == "collectors":
        query = query.where(~has_profile)
    elif draft.audience == "selected":
        query = query.where(User.id.in_(draft.user_ids))
    found = list((await db.execute(query.order_by(User.full_name, User.id))).scalars())
    if not found:
        raise MessageError(NO_RECIPIENTS)
    return found


async def deactivated_count(db: AsyncSession, ids: list[uuid.UUID]) -> int:
    if not ids:
        return 0
    return (await db.execute(
        select(func.count()).select_from(User).where(User.id.in_(ids), User.is_active.is_(False))
    )).scalar_one()


async def search_users(db: AsyncSession, q: str) -> tuple[list[User], bool]:
    """(active users matching by name or email, whether there are more than shown)."""
    q = q.strip()
    if not q:
        return [], False
    pattern = f"%{_like_escape(q)}%"
    found = list((await db.execute(
        select(User).where(
            User.is_active.is_(True),
            or_(User.email.ilike(pattern, escape="\\"), User.full_name.ilike(pattern, escape="\\")),
        ).order_by(User.full_name, User.id).limit(SEARCH_LIMIT + 1)
    )).scalars())
    return found[:SEARCH_LIMIT], len(found) > SEARCH_LIMIT


async def users_by_id(db: AsyncSession, ids: list[uuid.UUID]) -> list[User]:
    """The active users already ticked, so they stay on the form across searches."""
    if not ids:
        return []
    return list((await db.execute(
        select(User).where(User.id.in_(ids[:MAX_SELECTED]), User.is_active.is_(True))
        .order_by(User.full_name, User.id)
    )).scalars())


async def _already_sent(db: AsyncSession, message_id: uuid.UUID) -> bool:
    return (await db.execute(
        select(AdminMessage.id).where(AdminMessage.id == message_id)
    )).first() is not None


async def send(db: AsyncSession, actor: User, message_id: uuid.UUID, draft: Draft) -> int:
    """Sends once per `message_id` and returns the number of recipients. Commits."""
    actor_id, actor_email = actor.id, str(actor.email)  # a rollback would expire `actor`
    if await _already_sent(db, message_id):
        raise AlreadySentError
    users = await recipients(db, draft)
    db.add(AdminMessage(
        id=message_id, sender_id=actor_id, sender_email=actor_email, title=draft.title,
        body=draft.body, link_url=draft.link_url, audience=draft.audience,
        recipient_count=len(users),
    ))
    try:
        await db.flush()  # claims the token before anyone is notified
    except IntegrityError:
        await db.rollback()
        if await _already_sent(db, message_id):
            raise AlreadySentError
        raise
    for user in users:
        await notifications_service.admin_message(
            db, message_id, user.id, title=draft.title, body=draft.body, link_url=draft.link_url
        )
    label = AUDIENCE_LABELS[draft.audience].lower()
    db.add(AdminAuditLog(
        actor_id=actor_id, actor_email=actor_email, action="notification_sent",
        # No single target account: the text says who it went to.
        target_email=f"{label}: {len(users)} recipient(s)",
    ))
    await db.commit()
    return len(users)


async def history(db: AsyncSession, *, page: int = 1) -> tuple[list[AdminMessage], int, int]:
    """(rows newest first, page, number of pages)."""
    total = (await db.execute(select(func.count()).select_from(AdminMessage))).scalar_one()
    pages = max(math.ceil(total / PAGE_SIZE), 1)
    page = min(max(page, 1), pages)
    rows = list((await db.execute(
        select(AdminMessage)
        .order_by(AdminMessage.created_at.desc(), AdminMessage.id.desc())
        .limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE)
    )).scalars())
    return rows, page, pages
