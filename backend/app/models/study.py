from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

ItemId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
ReviewId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{16,64}$")]
Rating = Literal["again", "partial", "clear"]


class StudySource(BaseModel):
    id: str
    title: str
    source_type: str
    created_at: str
    summary: str
    excerpt: str
    keywords: list[str]
    points: list[str]


class PriorThought(BaseModel):
    """A private reflection on the other source. Never part of a coach prompt."""
    created_at: str
    reflection: str


class StudyCard(BaseModel):
    source: StudySource
    reason: str
    prompt: str
    peer: StudySource | None
    shared: list[str]
    previous_id: str | None
    previous_reflection: str
    revisit: PriorThought | None = None
    intervals: dict[Rating, int]


class StudyPlan(BaseModel):
    local_date: str
    goal: int
    completed: int
    due: int
    week: list[int]
    saved_notes: int
    cards: list[StudyCard]


class CoachRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    item_id: ItemId
    peer_id: ItemId | None = None
    reflection: str = Field(default="", max_length=1000)


class ReviewRequest(CoachRequest):
    id: ReviewId
    previous_id: ReviewId | None = None
    rating: Rating
    action: str = Field(default="", max_length=300)


class StudyEntry(BaseModel):
    seq: int
    id: str
    item_id: str
    title: str
    peer_id: str | None
    peer_title: str | None
    rating: Rating
    interval_days: int
    due_at: str
    reflection: str
    todo_id: str | None
    action: str | None
    created_at: str
    latest: bool
    available: bool


class Evidence(BaseModel):
    source_id: str
    quote: str


class CoachResponse(BaseModel):
    mode: Literal["ai", "local"]
    feedback: str
    challenge: str
    action: str
    evidence: list[Evidence]
