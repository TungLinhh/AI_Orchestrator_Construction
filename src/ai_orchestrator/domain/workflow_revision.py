"""Explicit hiring brief changes. Evidence and permissions never come from edits."""

import math
from datetime import date
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class HiringCriterion(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    key: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
    max_points: Annotated[int, Field(gt=0, le=100, strict=True)]
    label: Annotated[str, Field(min_length=1, max_length=200)] | None = None


class HiringRubric(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rubric_spec: Annotated[list[HiringCriterion], Field(min_length=1, max_length=20)]
    rubric_threshold: Annotated[int, Field(ge=0, le=100, strict=True)] = 70

    @model_validator(mode="after")
    def coverage(self) -> HiringRubric:
        if len({row.key for row in self.rubric_spec}) != len(self.rubric_spec):
            raise ValueError("Rubric criterion keys must be unique")
        if not math.isclose(sum(row.max_points for row in self.rubric_spec), 100):
            raise ValueError("Rubric weights must total 100 points")
        return self


class HiringBrief(BaseModel):
    model_config = ConfigDict(extra="forbid")
    position: Annotated[str, Field(min_length=3, max_length=200)]
    boss_brief: Annotated[str, Field(min_length=20, max_length=10000)]
    salary_min: Annotated[int, Field(gt=0, strict=True)]
    salary_max: Annotated[int, Field(gt=0, strict=True)]
    start_date: date
    rubric_spec: list[HiringCriterion] | None = None
    rubric_threshold: Annotated[int, Field(ge=0, le=100, strict=True)] | None = None

    @model_validator(mode="after")
    def salary_range(self) -> HiringBrief:
        if self.salary_min > self.salary_max:
            raise ValueError("Minimum salary must not exceed maximum salary")
        if self.rubric_spec is not None:
            HiringRubric(
                rubric_spec=self.rubric_spec,
                rubric_threshold=self.rubric_threshold if self.rubric_threshold is not None else 70,
            )
        return self


def brief_diff(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"field": key, "before": before.get(key), "after": value}
        for key, value in after.items()
        if before.get(key) != value
    ]
