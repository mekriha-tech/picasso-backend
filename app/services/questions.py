"""Ask a question (issue #89): users ask, an admin answers once or closes without a reply.

A user may have OPEN_LIMIT unanswered questions. Asking is serialised on the user's row, and
answering or closing on the question's row, so neither rule can be beaten by parallel requests.
"""
import math
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.artist_application import ArtistApplication
from app.models.artwork import Artwork
from app.models.question import (
    QUESTION_STATUSES, STATUS_ANSWERED, STATUS_CLOSED, STATUS_OPEN, Question,
)
from app.models.user import User
from app.services import catalogue
from app.services import notifications as notifications_service
from app.services.pagination import decode_cursor, encode_cursor

MAX_MESSAGE_LENGTH = 2000
MAX_ANSWER_LENGTH = 5000
OPEN_LIMIT = 5
PAGE_SIZE = 25

# Fixed user-facing copy.
MESSAGE_REQUIRED = "Write your question."
MESSAGE_TOO_LONG = f"Your question can be at most {MAX_MESSAGE_LENGTH} characters."
TOO_MANY_OPEN = (
    f"You already have {OPEN_LIMIT} unanswered questions. "
    "Please wait for a reply before asking another."
)
ARTWORK_NOT_FOUND = "Artwork not found"
INVALID_CURSOR = "Invalid cursor"
# Admin panel copy.
ANSWER_REQUIRED = "Write a reply."
ANSWER_TOO_LONG = f"The reply can be at most {MAX_ANSWER_LENGTH} characters."
NOT_OPEN = "This question has already been answered or closed. Nothing was changed."
NOT_FOUND = "Question not found."

FILTERS = (STATUS_OPEN, STATUS_ANSWERED, STATUS_CLOSED, "all")


class QuestionError(Exception):
    """A refusal with the HTTP status and detail the route should answer with."""

    def __init__(self, status_code: int, detail):
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


def _as_utc(value: datetime | None) -> datetime | None:
    """SQLite (tests) hands back naive datetimes; Postgres aware ones. Everything is UTC."""
    if value is None or value.tzinfo:
        return value
    return value.replace(tzinfo=timezone.utc)


def _clean(text: str) -> str:
    """A textarea's CRLF counts as one character; Postgres cannot store NUL."""
    return text.replace("\r\n", "\n").replace("\x00", "").strip()


async def _views(db: AsyncSession, questions: list[Question]) -> list[dict]:
    """The user's JSON shape. The artwork is linked only while its page is public."""
    cards = await catalogue.public_artwork_links(
        db, [q.artwork_id for q in questions if q.artwork_id]
    )
    return [
        {
            "id": q.id, "message": q.message, "artwork": cards.get(q.artwork_id),
            "status": q.status, "answer": q.answer, "answered_at": _as_utc(q.answered_at),
            "created_at": _as_utc(q.created_at),
        }
        for q in questions
    ]


# ---- users ----

async def ask(
    db: AsyncSession, user_id: uuid.UUID, message: str, artwork_id: uuid.UUID | None = None
) -> dict:
    """Commits."""
    message = _clean(message)
    if not message:
        raise QuestionError(422, {"message": [MESSAGE_REQUIRED]})
    if len(message) > MAX_MESSAGE_LENGTH:
        raise QuestionError(422, {"message": [MESSAGE_TOO_LONG]})
    # Serialise this user's questions so count-then-insert cannot overshoot the limit.
    await db.execute(select(User.id).where(User.id == user_id).with_for_update())
    if artwork_id is not None and not await catalogue.is_publicly_visible(db, artwork_id):
        await db.rollback()
        raise QuestionError(404, ARTWORK_NOT_FOUND)
    open_count = (
        await db.execute(
            select(func.count()).select_from(Question).where(
                Question.user_id == user_id, Question.status == STATUS_OPEN
            )
        )
    ).scalar_one()
    if open_count >= OPEN_LIMIT:
        await db.rollback()
        raise QuestionError(409, TOO_MANY_OPEN)
    question = Question(
        user_id=user_id, artwork_id=artwork_id, message=message, status=STATUS_OPEN
    )
    db.add(question)
    await db.commit()
    return (await _views(db, [question]))[0]


async def list_for_user(
    db: AsyncSession, user_id: uuid.UUID, *, limit: int, cursor: str | None
) -> tuple[list[dict], str | None]:
    """(items, next_cursor), newest first."""
    query = select(Question).where(Question.user_id == user_id)
    if cursor:
        decoded = decode_cursor(cursor)
        try:
            created_at = datetime.fromisoformat(decoded[0])
        except (TypeError, ValueError):
            raise QuestionError(400, INVALID_CURSOR)
        query = query.where(or_(
            Question.created_at < created_at,
            and_(Question.created_at == created_at, Question.id < decoded[1]),
        ))
    rows = list((await db.execute(
        query.order_by(Question.created_at.desc(), Question.id.desc()).limit(limit + 1)
    )).scalars())
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = encode_cursor(rows[-1].created_at, rows[-1].id)
    return await _views(db, rows), next_cursor


# ---- admin ----

@dataclass
class QuestionRow:
    question: Question
    name: str
    email: str
    phone: str | None
    artwork: Artwork | None


def normalise_filter(value: str | None) -> str:
    return value if value in FILTERS else STATUS_OPEN


async def open_count(db: AsyncSession) -> int:
    return (
        await db.execute(
            select(func.count()).select_from(Question).where(Question.status == STATUS_OPEN)
        )
    ).scalar_one()


def _admin_query():
    return (
        select(Question, User.full_name, User.email, User.phone, Artwork)
        .join(User, User.id == Question.user_id)
        .outerjoin(Artwork, Artwork.id == Question.artwork_id)
    )


async def list_questions(
    db: AsyncSession, *, status: str = STATUS_OPEN, page: int = 1
) -> tuple[list[QuestionRow], int, int]:
    """(rows, total, pages). Open questions longest waiting first; the others newest first."""
    status = normalise_filter(status)
    query = _admin_query()
    count = select(func.count()).select_from(Question)
    if status in QUESTION_STATUSES:
        query = query.where(Question.status == status)
        count = count.where(Question.status == status)
    total = (await db.execute(count)).scalar_one()
    pages = max(math.ceil(total / PAGE_SIZE), 1)
    page = min(max(page, 1), pages)
    order = Question.created_at.asc() if status == STATUS_OPEN else Question.created_at.desc()
    raw = (
        await db.execute(
            query.order_by(order, Question.id).limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE)
        )
    ).all()
    return [QuestionRow(*r) for r in raw], total, pages


async def _application_phone(db: AsyncSession, user_id: uuid.UUID) -> str | None:
    return (
        await db.execute(
            select(ArtistApplication.phone)
            .where(ArtistApplication.user_id == user_id, ArtistApplication.phone.is_not(None))
            .order_by(ArtistApplication.created_at.desc()).limit(1)
        )
    ).scalar_one_or_none()


async def get_detail(db: AsyncSession, question_id: uuid.UUID) -> QuestionRow | None:
    raw = (await db.execute(_admin_query().where(Question.id == question_id))).first()
    if raw is None:
        return None
    row = QuestionRow(*raw)
    if not row.phone:
        row.phone = await _application_phone(db, row.question.user_id)
    return row


async def _lock_open(db: AsyncSession, question_id: uuid.UUID) -> Question:
    question = (
        await db.execute(
            select(Question).where(Question.id == question_id).with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()
    if question is None:
        await db.rollback()
        raise QuestionError(404, NOT_FOUND)
    if question.status != STATUS_OPEN:
        await db.rollback()
        raise QuestionError(409, NOT_OPEN)
    return question


async def answer(db: AsyncSession, question_id: uuid.UUID, admin: User, text: str) -> None:
    """Records the one answer and tells the user, in one transaction. Commits."""
    text = _clean(text)
    if not text:
        raise QuestionError(422, ANSWER_REQUIRED)
    if len(text) > MAX_ANSWER_LENGTH:
        raise QuestionError(422, ANSWER_TOO_LONG)
    question = await _lock_open(db, question_id)
    question.status = STATUS_ANSWERED
    question.answer = text
    question.answered_at = datetime.now(timezone.utc)
    question.answered_by = admin.id
    await notifications_service.question_answered(db, question.id, question.user_id)
    await db.commit()


async def close(db: AsyncSession, question_id: uuid.UUID) -> None:
    """Closes without a reply; the user is not notified. Commits."""
    question = await _lock_open(db, question_id)
    question.status = STATUS_CLOSED
    await db.commit()
