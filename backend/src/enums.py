from enum import StrEnum


class Role(StrEnum):
    ANALYST = "analyst"
    REVIEWER = "reviewer"
    READER = "reader"


class RunState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class Verdict(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


class SlotState(StrEnum):
    OCCUPIED = "occupied"  # 已占、未开烧
    FIRED = "fired"        # 已开烧，预测区间已冻结


class SlotOrigin(StrEnum):
    PLANNED = "planned"       # 按占位时的原板开烧
    SUBSTITUTED = "substituted"  # 跌线后换入替补板开烧


class SubmissionState(StrEnum):
    SUBMITTED = "submitted"  # 已送检，等待实测入账
    MEASURED = "measured"    # 实测已入账


class PlateClaimKind(StrEnum):
    SLOT = "slot"
    SUBMISSION = "submission"
