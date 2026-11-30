from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.enums import SlotOrigin, SlotState, SubmissionState


PlateId = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")


class SlotInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    position: int = Field(ge=1, le=2000)
    plate_id: str = PlateId


class ScheduleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=3, max_length=120, pattern=r"^[^/\\]+$")
    slots: list[SlotInput] = Field(min_length=1, max_length=2000)


class SubmissionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    plate_id: str = PlateId


class MeasureInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    measured_bending_mpa: float = Field(ge=0, le=120)


class SubstituteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    plate_ids: list[str] = Field(min_length=1, max_length=2000)


class SingleSubstituteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    plate_id: str = PlateId


class FireDecision(BaseModel):
    plate_id: str
    predicted_bending_mpa: float
    predictive_lower_mpa: float
    predictive_upper_mpa: float
    lower_clears: bool
    meets_envelope: bool


class SupplementaryAction(BaseModel):
    plate_id: str
    expected_width_reduction: float


class SlotView(BaseModel):
    id: UUID
    schedule_id: UUID
    position: int
    plate_id: str
    status: SlotState
    predicted_bending_mpa: float
    predictive_lower_mpa: float
    predictive_upper_mpa: float
    interval_width_mpa: float
    fired_plate_id: str | None
    origin: SlotOrigin | None
    substitute_plate_id: str | None
    covered: bool
    fired_at: datetime | None
    fire_decision: FireDecision
    planned_decision: FireDecision | None
    substituted: bool


class SubmissionItem(BaseModel):
    id: UUID
    schedule_id: UUID
    plate_id: str
    status: SubmissionState
    expected_width_reduction: float
    measured_bending_mpa: float | None
    confirmed_at: datetime
    measured_at: datetime | None


class FiringReceipt(BaseModel):
    id: UUID
    schedule_id: UUID
    dataset_sha256: str
    fired_planned: list[int]
    fired_substituted: list[int]
    held: list[int]
    minimum_mpa: float | None
    request_key: str | None
    created_by: UUID
    created_at: datetime


class ScheduleDetail(BaseModel):
    id: UUID
    run_id: UUID
    name: str
    minimum_mpa: float
    created_at: datetime
    slots: list[SlotView]
    submissions: list[SubmissionItem]
    total_pending_width_mpa: float
    shortfall: list[int]
    receipt: FiringReceipt | None


class Recommendation(BaseModel):
    schedule_id: UUID
    pending_width_mpa: float
    recommended: list[SupplementaryAction]
    ranking: list[SupplementaryAction]


class FiringPlanItem(BaseModel):
    position: int
    action: str  # fire_planned | fire_substituted | hold
    plate_id: str | None
    predicted_bending_mpa: float | None
    predictive_lower_mpa: float | None
    predictive_upper_mpa: float | None


class FiringPlan(BaseModel):
    schedule_id: UUID
    minimum_mpa: float
    slots: list[FiringPlanItem]
    kept: int
    held: int
