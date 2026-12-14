"""Contracts for private questions, deliberate source selection and revision history."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.models.study import ItemId, ReviewId

Term = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=40)]
Side = Literal["support", "against", "pending", "dismissed", "remove"]


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CreateInquiry(Command):
    id: ReviewId
    question: str = Field(min_length=3, max_length=160)
    terms: list[Term] = Field(min_length=1, max_length=6)

    @field_validator("terms")
    @classmethod
    def distinct_terms(cls, values: list[str]) -> list[str]:
        return list({v.casefold(): v for v in values}.values())


class Revision(Command):
    revision: int = Field(ge=1)


class MarkSource(Revision):
    side: Side


class PauseInquiry(Revision):
    paused: bool


class Selection(Revision):
    fingerprint: str = Field(pattern=r"^[a-f0-9]{32}$")


class SaveJudgment(Selection):
    attempt: ReviewId
    judgment: str = Field(min_length=2, max_length=1200)
    reversal: str = Field(min_length=2, max_length=500)
    action: str = Field(default="", max_length=180)
    days: Literal[1, 3, 7, 14, 30, 90] = 7


class Challenge(Selection):
    item_ids: list[ItemId] = Field(min_length=1, max_length=6)

    @field_validator("item_ids")
    @classmethod
    def distinct_sources(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("不能重复选择同一来源")
        return values
