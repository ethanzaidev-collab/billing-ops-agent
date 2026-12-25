"""Who may approve, in which order, and how they prove who they are."""

from __future__ import annotations

import hashlib
import secrets
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from billops.settings import ROOT

REVIEWERS_FILE = ROOT / "config" / "reviewers.yml"


def same_person(one: str | None, other: str | None) -> bool:
    return bool(one and other) and one.strip().lower() == other.strip().lower()


class Rota(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_timeout_hours: float = Field(gt=0)
    reviewers: list[str] = Field(min_length=2)

    @field_validator("reviewers")
    @classmethod
    def tidy(cls, reviewers: list[str]) -> list[str]:
        reviewers = [reviewer.strip().lower() for reviewer in reviewers]
        if len(set(reviewers)) != len(reviewers):
            raise ValueError("A reviewer is listed twice")
        return reviewers

    @classmethod
    def load(cls, path: Path = REVIEWERS_FILE) -> Rota:
        return cls.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))

    def next(self, ticket: dict[str, Any], after: str | None = None) -> str | None:
        """The first reviewer, or the one after `after`. Skips whoever sent or filed the ticket."""
        start = self.reviewers.index(after) + 1 if after in self.reviewers else 0
        for reviewer in self.reviewers[start:]:
            if not same_person(reviewer, ticket["sender"]) and not same_person(reviewer, ticket.get("filed_by")):
                return reviewer
        return None


def new_token() -> tuple[str, str]:
    """A secret to hand over once, and the hash that is stored."""
    token = f"bo_{secrets.token_urlsafe(32)}"
    return token, token_hash(token)


def token_hash(token: str) -> str:
    # A plain hash is enough: the token is 256 random bits, there is nothing to guess.
    return hashlib.sha256(token.encode()).hexdigest()
