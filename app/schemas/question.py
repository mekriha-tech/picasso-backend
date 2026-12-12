import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class QuestionIn(BaseModel):
    # Length is checked by the service, which answers with fixed copy.
    message: str
    artwork_id: uuid.UUID | None = None


class QuestionArtworkOut(BaseModel):
    slug: str
    title: str


class QuestionOut(BaseModel):
    id: uuid.UUID
    message: str
    artwork: QuestionArtworkOut | None
    status: Literal["open", "answered", "closed"]
    answer: str | None
    answered_at: datetime | None
    created_at: datetime


class QuestionPage(BaseModel):
    items: list[QuestionOut]
    next_cursor: str | None
