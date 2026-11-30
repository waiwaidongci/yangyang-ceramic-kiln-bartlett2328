from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query

from src.cache import write_allowed
from src.enums import Role
from src.errors import Problem
from src.principal import current_user, require
from src.schemas.firing import (
    FiringPlan,
    MeasureInput,
    Recommendation,
    ScheduleDetail,
    ScheduleInput,
    SingleSubstituteInput,
    SubmissionInput,
    SubmissionItem,
    SubstituteInput,
)
from src.services import firing


router = APIRouter(tags=["Firing schedules"])


# --- Schedules -------------------------------------------------------------

@router.post("/runs/{run_id}/firing-schedules", response_model=ScheduleDetail, status_code=201)
def create_schedule(run_id: UUID, data: ScheduleInput, user=Depends(require(Role.ANALYST))):
    if not write_allowed(f"firing-schedule:{user['id']}", 12):
        raise Problem(429, "firing_limited", "Schedule quota reached.")
    return firing.create_schedule(run_id, data, user["id"])


@router.get("/runs/{run_id}/firing-schedules")
def list_schedules(
    run_id: UUID,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return firing.list_schedules(run_id, limit, offset)


@router.get("/firing-schedules/{schedule_id}", response_model=ScheduleDetail)
def schedule_detail(schedule_id: UUID, _user=Depends(current_user)):
    return firing.schedule_detail(schedule_id)


# --- Substitutes -----------------------------------------------------------

@router.post("/firing-schedules/{schedule_id}/substitutes", response_model=ScheduleDetail)
def provide_substitutes(schedule_id: UUID, data: SubstituteInput,
                        user=Depends(require(Role.ANALYST))):
    if not write_allowed(f"firing-substitute:{user['id']}", 40):
        raise Problem(429, "firing_limited", "Substitute quota reached.")
    return firing.provide_substitutes(schedule_id, data, user["id"])


@router.put("/firing-schedules/{schedule_id}/slots/{slot_id}/substitute",
            response_model=ScheduleDetail)
def assign_substitute(schedule_id: UUID, slot_id: UUID, data: SingleSubstituteInput,
                      user=Depends(require(Role.ANALYST))):
    return firing.assign_substitute(schedule_id, slot_id, data, user["id"])


# --- Submissions -----------------------------------------------------------

@router.get("/firing-schedules/{schedule_id}/recommendation", response_model=Recommendation)
def recommendation(schedule_id: UUID, _user=Depends(current_user)):
    """Largest expected shrink in total pending interval width for one test."""
    return firing.recommend_submission(schedule_id)


@router.post("/firing-schedules/{schedule_id}/submissions",
             response_model=SubmissionItem, status_code=201)
def submit(
    schedule_id: UUID,
    data: SubmissionInput,
    key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=96)],
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"firing-submit:{user['id']}", 40):
        raise Problem(429, "firing_limited", "Submission quota reached.")
    return firing.submit_for_test(schedule_id, data, user["id"], key)


@router.post("/firing-schedules/{schedule_id}/submissions/{submission_id}/measurement",
             response_model=SubmissionItem)
def measure(schedule_id: UUID, submission_id: UUID, data: MeasureInput,
            _user=Depends(current_user)):
    return firing.record_measurement(schedule_id, submission_id, data)


# --- Firing ----------------------------------------------------------------

@router.get("/firing-schedules/{schedule_id}/plan", response_model=FiringPlan)
def plan(schedule_id: UUID, _user=Depends(current_user)):
    return firing.plan_firing(schedule_id)


@router.post("/firing-schedules/{schedule_id}/fire", response_model=ScheduleDetail)
def fire(
    schedule_id: UUID,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require(Role.REVIEWER)),
):
    if not write_allowed(f"firing-fire:{user['id']}", 20):
        raise Problem(429, "firing_limited", "Firing quota reached.")
    return firing.fire_slots(schedule_id, user["id"], key)
