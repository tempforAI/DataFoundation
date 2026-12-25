"""Typed quality metadata projections; no route or runtime capability."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from datafoundation.pipeline.quality_result import RuleKind, Severity

RunOn = Literal["manual", "cron", "after_write"]


def _default_threshold() -> dict[str, object]:
    return {"max_violations": 0}


class QualityRuleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_id: UUID
    name: str = Field(min_length=1, max_length=50)
    description: str = Field(default="", max_length=200)
    type: RuleKind
    params: dict[str, object]
    severity: Severity = "warn"
    threshold: dict[str, object] = Field(default_factory=_default_threshold)
    run_on: RunOn
    schedule: dict[str, object] | None = None
    owner_id: UUID | None = None
    enabled: bool = True


class QualityResultMetadata(BaseModel):
    id: UUID
    rule_id: UUID
    dataset_id: UUID
    started_at: datetime
    finished_at: datetime
    # Neither a historical label nor an unbound/synthetic result establishes
    # current quality. No counts, raw values, sample keys, or internal evidence.
    details_redacted: Literal[True] = True


class QualityRuleMetadata(BaseModel):
    id: UUID
    dataset_id: UUID
    name: str
    type: RuleKind
    severity: Severity
    run_on: RunOn
    enabled: bool
    owner_id: UUID
    system_origin: Literal["", "semantic_entity"]
    created_at: datetime
    updated_at: datetime
    details_redacted: bool
    description: str | None = None
    params: dict[str, object] | None = None
    threshold: dict[str, object] | None = None
    schedule: dict[str, object] | None = None


class QualityRulePage(BaseModel):
    items: list[QualityRuleMetadata]
    total: int


class QualityResultPage(BaseModel):
    items: list[QualityResultMetadata]
    total: int
