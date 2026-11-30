"""Firing-slot scheduling on top of an approved firing-strength run.

业务规则（与岗位交接一致）：

* 只用获批的试烧抗折强度运行建立窑次排程；
* 每个已占未开烧位在送检前都必须持有一块**符合工况、预测下限过线**的替补；替补可
  调配但不可共用（一个排程位一块）；
* 送检挑同窑未排板里"预计让待开烧板总区间宽度缩得最多"的一块，送检压碎它；
* 送检与占位都写确认时间，并发按确认先后算；同 ``Idempotency-Key`` 重试不重复送检；
* 实测入账后按重估区间决定能否开烧；下限跌线就换板；替补不够时尽量多保住排程位；
* 已开烧的位冻结当时的预测区间，回读不重算。

模型：用运行里的实测历史拟合 :class:`firing.Fit`；送检入账后把该板并入历史重估待
开烧板。开烧判定、换板与回读都由同一套重估结果派生。所有陶板都来自同一窑次，因此
每块板的特征都能从运行输入批次里查到。
"""
from psycopg.errors import UniqueViolation
import sqlite3

from src.database import pool
from src.domain import firing
from src.enums import RunState, SlotOrigin, SlotState, SubmissionState, Verdict
from src.errors import Problem
from src.models import audit, firing as store, reviews, runs


# PostgreSQL raises UniqueViolation; the sqlite test harness raises IntegrityError.
_UNIQUE_VIOLATIONS = (UniqueViolation, sqlite3.IntegrityError)


# --- Loading ---------------------------------------------------------------

def _approved_run(conn, run_id):
    run = runs.retrieve(conn, run_id)
    if run is None:
        raise Problem(404, "run_missing", "Run was not found.")
    review = reviews.retrieve(conn, run_id)
    if review is None or review["verdict"] != Verdict.APPROVE:
        raise Problem(409, "release_not_approved", "Firing schedules require an approved run.")
    if run["state"] != RunState.SUCCEEDED:
        raise Problem(409, "run_not_complete", "The firing run is not complete.")
    return run


def _batch(conn, run):
    rows = conn.execute(
        "SELECT rows FROM datasets WHERE id=%s", (run["dataset_id"],)).fetchone()["rows"]
    return {row["id"]: row for row in rows}


def _measured(conn, schedule_id):
    return {row["plate_id"]: float(row["measured_bending_mpa"])
            for row in store.list_submissions(conn, schedule_id)
            if row["status"] == SubmissionState.MEASURED.value}


def _fit(conn, run, measured):
    combined = firing.combine_history(list(_batch(conn, run).values()), measured)
    return firing.Fit.build([row for row in combined if row["observed"]])


def _estimate(fit, batch, measured, plate_id):
    if plate_id in measured:
        value = measured[plate_id]
        return {"mean": value, "lower": value, "upper": value, "plate_id": plate_id}
    means, lowers, uppers = fit.interval([firing.feature_tuple(batch[plate_id])])
    return {"mean": float(means[0]), "lower": float(lowers[0]), "upper": float(uppers[0]),
            "plate_id": plate_id}


# --- Schedule creation -----------------------------------------------------

def create_schedule(run_id, data, actor_id):
    with pool.connection() as conn, conn.transaction():
        run = _approved_run(conn, run_id)
        if store.schedule_by_name(conn, run_id, data.name) is not None:
            raise Problem(409, "schedule_exists", "That firing schedule name is already in use.")
        positions = [slot.position for slot in data.slots]
        if len(set(positions)) != len(positions):
            raise Problem(422, "duplicate_slot_position", "Slot positions must be unique.")
        plate_ids = [slot.plate_id for slot in data.slots]
        if len(set(plate_ids)) != len(plate_ids):
            raise Problem(422, "duplicate_slot_plate", "A plate cannot occupy two slots.")

        batch = _batch(conn, run)
        fit = _fit(conn, run, {})
        missing = [plate_id for plate_id in plate_ids if plate_id not in batch]
        if missing:
            raise Problem(422, "slot_plate_unknown",
                          f"Slots reference plates absent from the run batch: {missing}.")
        outside = [plate_id for plate_id in plate_ids
                   if not fit.fits_envelope(firing.feature_tuple(batch[plate_id]))]
        if outside:
            raise Problem(422, "slot_plate_out_of_envelope",
                          f"Slots reference plates outside the calibrated working envelope: {outside}.")

        schedule = store.create_schedule(
            conn, run_id, data.name, float(run["parameters"]["minimum_mpa"]), actor_id)
        means, lowers, uppers = fit.interval([firing.feature_tuple(batch[p]) for p in plate_ids])
        for slot_input, mean, lower, upper in zip(data.slots, means, lowers, uppers):
            slot = store.insert_slot(conn, schedule["id"], slot_input.position,
                                     slot_input.plate_id, float(mean), float(lower), float(upper))
            try:
                store.claim_plate(conn, run_id, schedule["id"], slot_input.plate_id, "slot",
                                  slot_id=slot["id"])
            except _UNIQUE_VIOLATIONS:
                # Submission and slot occupation race for the same plate; the one whose
                # claim commits first wins by confirmation order, the other is rejected.
                raise Problem(409, "plate_claimed",
                              f"Plate {slot_input.plate_id} was already claimed by a "
                              "concurrent submission or slot; reload and retry.") from None
        audit.record(conn, actor_id, "firing.schedule_created", schedule["id"],
                     {"run_id": str(run_id), "name": data.name, "slots": len(plate_ids)})
        return _detail(conn, schedule["id"])


def list_schedules(run_id, limit, offset):
    with pool.connection() as conn:
        _approved_run(conn, run_id)
        return store.list_schedules(conn, run_id, limit, offset)


# --- Detail / read-back ----------------------------------------------------

def schedule_detail(schedule_id):
    with pool.connection() as conn:
        if store.retrieve_schedule(conn, schedule_id) is None:
            raise Problem(404, "schedule_missing", "Firing schedule was not found.")
        return _detail(conn, schedule_id, receipt=_receipt_view(store.latest_receipt(conn, schedule_id)))


def _detail(conn, schedule_id, receipt=None):
    schedule = store.retrieve_schedule(conn, schedule_id)
    run = _approved_run(conn, schedule["run_id"])
    measured = _measured(conn, schedule_id)
    batch = _batch(conn, run)
    fit = _fit(conn, run, measured)
    slots = store.slots_for(conn, schedule_id)
    substitutions = store.active_substitutes(conn, schedule_id)
    submissions = store.list_submissions(conn, schedule_id)

    pending = [slot for slot in slots if slot["status"] == SlotState.OCCUPIED.value]
    estimates = {}
    for slot in pending:
        if slot["plate_id"] in measured or slot["plate_id"] in batch:
            estimates[slot["id"]] = _estimate(fit, batch, measured, slot["plate_id"])
    total_width = sum(est["upper"] - est["lower"] for est in estimates.values())
    views = [_slot_view(slot, estimates, substitutions, schedule, batch, fit) for slot in slots]
    shortfall = [slot["position"] for slot in pending if slot["id"] not in substitutions]
    return {
        "id": schedule["id"], "run_id": schedule["run_id"], "name": schedule["name"],
        "minimum_mpa": schedule["minimum_mpa"], "created_at": schedule["created_at"],
        "slots": views, "submissions": [_submission_view(row) for row in submissions],
        "total_pending_width_mpa": round(total_width, 6), "shortfall": shortfall,
        "receipt": receipt,
    }


def _slot_view(slot, estimates, substitutions, schedule, batch, fit):
    minimum = float(schedule["minimum_mpa"])
    fired = slot["status"] == SlotState.FIRED.value
    if fired:
        estimate = {"mean": slot["fired_mean_mpa"], "lower": slot["fired_lower_mpa"],
                    "upper": slot["fired_upper_mpa"], "plate_id": slot["fired_plate_id"]}
        substituted = slot["origin"] == SlotOrigin.SUBSTITUTED.value
    else:
        estimate = estimates.get(slot["id"]) or {
            "mean": slot["predicted_bending_mpa"], "lower": slot["predictive_lower_mpa"],
            "upper": slot["predictive_upper_mpa"], "plate_id": slot["plate_id"]}
        substituted = False
    plate_id = estimate["plate_id"]
    in_env = plate_id in batch and fit.fits_envelope(firing.feature_tuple(batch[plate_id]))
    decision = _decision(estimate, minimum, in_env)
    substitute = substitutions.get(slot["id"])
    return {
        "id": slot["id"], "schedule_id": slot["schedule_id"], "position": slot["position"],
        "plate_id": slot["plate_id"], "status": slot["status"],
        "predicted_bending_mpa": round(estimate["mean"], 6),
        "predictive_lower_mpa": round(estimate["lower"], 6),
        "predictive_upper_mpa": round(estimate["upper"], 6),
        "interval_width_mpa": round(estimate["upper"] - estimate["lower"], 6),
        "fired_plate_id": slot["fired_plate_id"], "origin": slot["origin"],
        "substitute_plate_id": substitute, "covered": fired or substitute is not None,
        "fired_at": slot["fired_at"], "fire_decision": decision,
        "planned_decision": None if fired else decision, "substituted": substituted,
    }


def _decision(estimate, minimum, fits_envelope=True):
    return {
        "plate_id": estimate["plate_id"],
        "predicted_bending_mpa": round(estimate["mean"], 6),
        "predictive_lower_mpa": round(estimate["lower"], 6),
        "predictive_upper_mpa": round(estimate["upper"], 6),
        "lower_clears": estimate["lower"] >= minimum,
        "meets_envelope": bool(fits_envelope),
    }


def _submission_view(row):
    return {
        "id": row["id"], "schedule_id": row["schedule_id"], "plate_id": row["plate_id"],
        "status": row["status"], "expected_width_reduction": row["expected_width_reduction"],
        "measured_bending_mpa": row["measured_bending_mpa"],
        "confirmed_at": row["confirmed_at"], "measured_at": row["measured_at"],
    }


def _receipt_view(row):
    if row is None:
        return None
    return {
        "id": row["id"], "schedule_id": row["schedule_id"],
        "dataset_sha256": row["dataset_sha256"],
        "fired_planned": list(row["fired_planned"]),
        "fired_substituted": list(row["fired_substituted"]),
        "held": list(row["held"]),
        "minimum_mpa": float(row["snapshot"]["minimum_mpa"]) if row["snapshot"].get("minimum_mpa") is not None else None,
        "request_key": row["request_key"],
        "created_by": row["created_by"], "created_at": row["created_at"],
    }


# --- Substitutes -----------------------------------------------------------

def _screen(batch, fit, schedule, offered, claimed):
    """Keep fresh, in-envelope, above-line plates; bucket the rest by reason."""
    minimum = float(schedule["minimum_mpa"])
    present = [plate_id for plate_id in offered if plate_id in batch]
    stats = {}
    if present:
        means, lowers, uppers = fit.interval([firing.feature_tuple(batch[p]) for p in present])
        stats = {p: (float(m), float(lo), float(up))
                 for p, m, lo, up in zip(present, means, lowers, uppers)}
    usable = []
    rejected = {"unknown": [], "claimed": [], "out_of_envelope": [], "below_line": []}
    for plate_id in offered:
        if plate_id not in batch:
            rejected["unknown"].append(plate_id)
        elif plate_id in claimed:
            rejected["claimed"].append(plate_id)
        elif not fit.fits_envelope(firing.feature_tuple(batch[plate_id])):
            rejected["out_of_envelope"].append(plate_id)
        elif stats[plate_id][1] < minimum:
            rejected["below_line"].append(plate_id)
        else:
            mean, lower, upper = stats[plate_id]
            usable.append({"id": plate_id, "mean": mean, "lower": lower, "upper": upper})
    return usable, rejected


def provide_substitutes(schedule_id, data, actor_id):
    """Assign fresh, in-envelope, above-line plates as substitutes to uncovered slots.

    Each substitute is claimed to exactly one slot (never shared) and can fill any
    uncovered occupied slot because eligibility is per-plate. A maximum bipartite
    matching covers as many slots as possible with the offered plates.
    """
    with pool.connection() as conn, conn.transaction():
        schedule = store.retrieve_schedule(conn, schedule_id, lock=True)
        if schedule is None:
            raise Problem(404, "schedule_missing", "Firing schedule was not found.")
        run = _approved_run(conn, schedule["run_id"])
        batch = _batch(conn, run)
        fit = _fit(conn, run, _measured(conn, schedule_id))
        occupied = store.occupied_slots(conn, schedule_id, lock=True)
        covered = set(store.active_substitutes(conn, schedule_id))
        uncovered = [slot for slot in occupied if slot["id"] not in covered]
        if not uncovered:
            raise Problem(409, "all_slots_covered", "Every occupied slot already has a substitute.")

        offered = list(dict.fromkeys(data.plate_ids))
        if len(offered) != len(data.plate_ids):
            raise Problem(422, "duplicate_substitute", "A substitute plate cannot be offered twice.")
        usable, rejected = _screen(batch, fit, schedule, offered,
                                   store.claimed_plates(conn, run["id"]))
        if not usable:
            raise Problem(422, "no_usable_substitute",
                          {"detail": "No offered plate is fresh, in-envelope and above the line.",
                           "rejected": rejected})

        # Every usable substitute can fill any uncovered slot (eligibility is
        # per-plate), so each board lists all uncovered slots as reachable.
        slot_ids = [slot["id"] for slot in uncovered]
        can_fill = {plate["id"]: set(slot_ids) for plate in usable}
        assignment, unmatched = firing.maximum_matching(slot_ids, can_fill)
        by_slot = {slot["id"]: slot for slot in uncovered}
        for slot_id, plate_id in sorted(assignment.items(),
                                        key=lambda item: by_slot[item[0]]["position"]):
            try:
                store.claim_plate(conn, run["id"], schedule_id, plate_id, "substitute",
                                  slot_id=slot_id)
            except _UNIQUE_VIOLATIONS:
                raise Problem(409, "substitute_conflict",
                              "A substitute plate was claimed concurrently; retry.") from None
        audit.record(conn, actor_id, "firing.substitutes_assigned", schedule_id,
                     {"assigned": len(assignment), "unmatched": len(unmatched), "rejected": rejected})
        return _detail(conn, schedule_id)


def assign_substitute(schedule_id, slot_id, data, actor_id):
    """Assign or replace a single slot's substitute, freeing the previous plate."""
    with pool.connection() as conn, conn.transaction():
        schedule = store.retrieve_schedule(conn, schedule_id, lock=True)
        if schedule is None:
            raise Problem(404, "schedule_missing", "Firing schedule was not found.")
        slot = store.retrieve_slot(conn, slot_id, lock=True)
        if slot is None or slot["schedule_id"] != schedule_id:
            raise Problem(404, "slot_missing", "Slot was not found.")
        if slot["status"] != SlotState.OCCUPIED.value:
            raise Problem(409, "slot_fired", "A fired slot cannot change its substitute.")
        run = _approved_run(conn, schedule["run_id"])
        batch = _batch(conn, run)
        fit = _fit(conn, run, _measured(conn, schedule_id))
        current = store.active_substitutes(conn, schedule_id).get(slot_id)
        claimed = store.claimed_plates(conn, run["id"])
        if current is not None:
            claimed = claimed - {current}
        usable, rejected = _screen(batch, fit, schedule, [data.plate_id], claimed)
        if not usable:
            raise Problem(422, "no_usable_substitute", rejected)
        if current is not None:
            store.release_substitute_claim(conn, slot_id)
        try:
            store.claim_plate(conn, run["id"], schedule_id, data.plate_id, "substitute",
                              slot_id=slot_id)
        except _UNIQUE_VIOLATIONS:
            raise Problem(409, "substitute_conflict",
                          "That plate is already claimed; choose another.") from None
        audit.record(conn, actor_id, "firing.substitute_assigned", schedule_id,
                     {"slot_id": str(slot_id), "plate_id": data.plate_id})
        return _detail(conn, schedule_id)


# --- Submissions -----------------------------------------------------------

def submit_for_test(schedule_id, data, actor_id, key):
    """Destructively test the unplaced plate that narrows pending slots most.

    Every occupied slot must already hold a qualifying substitute. The chosen
    plate is fresh and in-envelope. Idempotent on ``(schedule, key)`` so a lost
    response never tests a second plate.
    """
    if not key:
        raise Problem(400, "idempotency_required",
                      "Submitting a coupon requires an Idempotency-Key.")
    with pool.connection() as conn, conn.transaction():
        schedule = store.retrieve_schedule(conn, schedule_id, lock=True)
        if schedule is None:
            raise Problem(404, "schedule_missing", "Firing schedule was not found.")
        existing = store.submission_by_key(conn, schedule_id, key)
        if existing is not None:
            if existing["plate_id"] != data.plate_id:
                raise Problem(409, "request_key_conflict",
                              "Use a different key to test a different plate.")
            return _submission_view(existing)

        occupied = store.occupied_slots(conn, schedule_id)
        covered = set(store.active_substitutes(conn, schedule_id))
        missing = [slot["position"] for slot in occupied if slot["id"] not in covered]
        if missing:
            raise Problem(409, "slots_uncovered",
                          f"Every occupied slot needs a substitute before testing: {missing}.")

        run = _approved_run(conn, schedule["run_id"])
        batch = _batch(conn, run)
        fit = _fit(conn, run, _measured(conn, schedule_id))
        claimed = store.claimed_plates(conn, run["id"])
        plate_id = data.plate_id
        if plate_id not in batch:
            raise Problem(422, "unknown_plate", "The plate is absent from the run batch.")
        if plate_id in claimed:
            raise Problem(409, "plate_claimed", "That plate is already placed or being tested.")
        if not fit.fits_envelope(firing.feature_tuple(batch[plate_id])):
            raise Problem(422, "plate_out_of_envelope",
                          "The plate is outside the calibrated envelope.")
        targets = [batch[slot["plate_id"]] for slot in occupied if slot["plate_id"] in batch]
        reduction = firing.candidate_scores(fit, [batch[plate_id]], targets)[0]

        try:
            submission = store.insert_submission(
                conn, schedule_id, plate_id, reduction, actor_id, key)
            store.claim_plate(conn, run["id"], schedule_id, plate_id, "submission",
                              submission_id=submission["id"])
        except _UNIQUE_VIOLATIONS:
            raise Problem(409, "submission_conflict", "That plate or key was claimed concurrently; retry.") from None
        audit.record(conn, actor_id, "firing.coupon_submitted", schedule_id,
                     {"submission_id": str(submission["id"]), "plate_id": plate_id,
                      "expected_width_reduction": reduction})
        return _submission_view(submission)


def recommend_submission(schedule_id):
    """Return the unplaced plate with the largest expected total width reduction."""
    with pool.connection() as conn:
        schedule = store.retrieve_schedule(conn, schedule_id)
        if schedule is None:
            raise Problem(404, "schedule_missing", "Firing schedule was not found.")
        run = _approved_run(conn, schedule["run_id"])
        batch = _batch(conn, run)
        fit = _fit(conn, run, _measured(conn, schedule_id))
        claimed = store.claimed_plates(conn, run["id"])
        occupied = store.occupied_slots(conn, schedule_id)
        targets = [batch[slot["plate_id"]] for slot in occupied if slot["plate_id"] in batch]
        candidates = [batch[plate_id] for plate_id in sorted(batch)
                      if plate_id not in claimed
                      and fit.fits_envelope(firing.feature_tuple(batch[plate_id]))]
        scores = firing.candidate_scores(fit, candidates, targets)
        ranking = sorted(
            ({"plate_id": row["id"], "expected_width_reduction": round(score, 6)}
             for row, score in zip(candidates, scores)),
            key=lambda item: (-item["expected_width_reduction"], item["plate_id"]))
        return {"schedule_id": schedule_id,
                "pending_width_mpa": round(firing.width_of(fit, targets), 6),
                "recommended": ranking[:1], "ranking": ranking}


# --- Measurement + firing --------------------------------------------------

def record_measurement(schedule_id, submission_id, data):
    """Book the measured strength; the booked value refits every pending slot."""
    with pool.connection() as conn, conn.transaction():
        schedule = store.retrieve_schedule(conn, schedule_id, lock=True)
        if schedule is None:
            raise Problem(404, "schedule_missing", "Firing schedule was not found.")
        submission = store.retrieve_submission(conn, submission_id, lock=True)
        if submission is None or submission["schedule_id"] != schedule_id:
            raise Problem(404, "submission_missing", "Submission was not found.")
        if submission["status"] == SubmissionState.MEASURED.value:
            if submission["measured_bending_mpa"] == data.measured_bending_mpa:
                return _submission_view(submission)
            raise Problem(409, "already_measured", "This submission already has a measurement.")
        updated = store.measure_submission(conn, submission_id, data.measured_bending_mpa)
        audit.record(conn, None, "firing.measured", schedule_id,
                     {"submission_id": str(submission_id), "plate_id": submission["plate_id"],
                      "measured_bending_mpa": data.measured_bending_mpa})
        return _submission_view(updated)


def _firing_plan(fit, batch, measured, minimum, occupied, substitutes, submitted_plates):
    """Decide which occupied slots can fire and from which board.

    Returns ``(plan, held_positions)`` where ``plan`` maps slot id to
    ``{"plate_id", "origin", "estimate", "assigned_slot"}``.

    A slot fires from its own plan plate when that plate's re-estimated lower bound
    clears. Substitutes are *reallocatable*: any qualifying substitute board may
    fill any held slot, so maximum matching keeps the largest number of slots when
    substitute boards are short. ``assigned_slot`` records which slot originally
    held the chosen board (so claim reconciliation can free the right rows).
    """
    estimates = {slot["id"]: _estimate(fit, batch, measured, slot["plate_id"]) for slot in occupied}
    planned_fire = {slot["id"] for slot in occupied if estimates[slot["id"]]["lower"] >= minimum}
    held = [slot for slot in occupied if slot["id"] not in planned_fire]

    # Qualifying substitute boards, keyed by board; remember which slot held each.
    eligible_boards = {}
    board_owner = {}
    for slot in occupied:
        board = substitutes.get(slot["id"])
        if board is None or board in submitted_plates:
            continue
        board_estimate = _estimate(fit, batch, measured, board)
        if board_estimate["lower"] >= minimum:
            eligible_boards[board] = board_estimate
            board_owner[board] = slot["id"]

    can_fill = {board: {slot["id"] for slot in held} for board in eligible_boards}
    assignment, _unmatched = firing.maximum_matching([slot["id"] for slot in held], can_fill)

    plan = {}
    for slot in occupied:
        if slot["id"] in planned_fire:
            plan[slot["id"]] = {"plate_id": slot["plate_id"], "origin": SlotOrigin.PLANNED.value,
                                "estimate": estimates[slot["id"]], "assigned_slot": slot["id"]}
    for slot_id, board in assignment.items():
        plan[slot_id] = {"plate_id": board, "origin": SlotOrigin.SUBSTITUTED.value,
                         "estimate": eligible_boards[board], "assigned_slot": board_owner[board]}
    held_positions = [slot["position"] for slot in held if slot["id"] not in plan]
    return plan, held_positions


def fire_slots(schedule_id, actor_id, key=None):
    """Fire every pending slot that can clear the line under the re-estimation.

    A slot fires from its planned plate when the re-estimated lower bound clears.
    Otherwise the slot is saved by a qualifying substitute board, which may be
    re-allocated from another slot; maximum matching keeps as many schedule slots
    as possible when boards are short. Intervals are frozen on each fired slot and
    a receipt records the outcome for later read-back. Repeating the call with the
    same ``key`` returns the original receipt without firing again.
    """
    with pool.connection() as conn, conn.transaction():
        schedule = store.retrieve_schedule(conn, schedule_id, lock=True)
        if schedule is None:
            raise Problem(404, "schedule_missing", "Firing schedule was not found.")
        if key is not None:
            done = store.receipt_by_key(conn, schedule_id, key)
            if done is not None:
                return _detail(conn, schedule_id, receipt=_receipt_view(done))
        run = _approved_run(conn, schedule["run_id"])
        batch = _batch(conn, run)
        measured = _measured(conn, schedule_id)
        fit = _fit(conn, run, measured)
        minimum = float(schedule["minimum_mpa"])
        occupied = store.occupied_slots(conn, schedule_id, lock=True)
        substitutes = store.active_substitutes(conn, schedule_id)
        submitted = store.claim_plates_by_kind(conn, run["id"], "submission")

        plan, held_positions = _firing_plan(
            fit, batch, measured, minimum, occupied, substitutes, submitted)
        if not plan and not occupied:
            raise Problem(409, "nothing_pending", "No occupied slot remains to fire.")

        by_id = {slot["id"]: slot for slot in occupied}
        fired_planned, fired_substituted = [], []
        for slot_id, choice in sorted(plan.items(), key=lambda item: by_id[item[0]]["position"]):
            slot = by_id[slot_id]
            estimate = choice["estimate"]
            store.fire_slot(conn, slot_id, choice["plate_id"], choice["origin"],
                            estimate["mean"], estimate["lower"], estimate["upper"])
            if choice["origin"] == SlotOrigin.PLANNED.value:
                fired_planned.append(slot["position"])
            else:
                fired_substituted.append(slot["position"])
        _settle_claims(conn, run["id"], schedule_id, occupied, substitutes, plan)
        results = {"fired_planned": sorted(fired_planned),
                   "fired_substituted": sorted(fired_substituted),
                   "held": sorted(held_positions)}
        receipt = store.insert_receipt(
            conn, schedule_id, key, run["report"]["dataset_sha256"],
            results["fired_planned"], results["fired_substituted"], results["held"],
            {**results, "minimum_mpa": minimum}, actor_id)
        if receipt is None:
            receipt = store.receipt_by_key(conn, schedule_id, key)
        audit.record(conn, actor_id, "firing.slots_fired", schedule_id, results)
        return _detail(conn, schedule_id, receipt=_receipt_view(receipt))


def plan_firing(schedule_id):
    """Preview the fire decision for every pending slot without changing anything."""
    with pool.connection() as conn:
        schedule = store.retrieve_schedule(conn, schedule_id)
        if schedule is None:
            raise Problem(404, "schedule_missing", "Firing schedule was not found.")
        run = _approved_run(conn, schedule["run_id"])
        batch = _batch(conn, run)
        measured = _measured(conn, schedule_id)
        fit = _fit(conn, run, measured)
        minimum = float(schedule["minimum_mpa"])
        occupied = store.occupied_slots(conn, schedule_id)
        substitutes = store.active_substitutes(conn, schedule_id)
        submitted = store.claim_plates_by_kind(conn, run["id"], "submission")
        plan, held = _firing_plan(fit, batch, measured, minimum, occupied, substitutes, submitted)

        slots = []
        for slot in sorted(occupied, key=lambda row: row["position"]):
            choice = plan.get(slot["id"])
            if choice is None:
                slots.append({"position": slot["position"], "action": "hold",
                              "plate_id": None, "predicted_bending_mpa": None,
                              "predictive_lower_mpa": None, "predictive_upper_mpa": None})
            else:
                action = ("fire_planned" if choice["origin"] == SlotOrigin.PLANNED.value
                          else "fire_substituted")
                est = choice["estimate"]
                slots.append({"position": slot["position"], "action": action,
                              "plate_id": choice["plate_id"],
                              "predicted_bending_mpa": round(est["mean"], 6),
                              "predictive_lower_mpa": round(est["lower"], 6),
                              "predictive_upper_mpa": round(est["upper"], 6)})
        return {"schedule_id": schedule_id, "minimum_mpa": minimum, "slots": slots,
                "kept": len(plan), "held": len(held)}


def _settle_claims(conn, run_id, schedule_id, occupied, substitutes, plan):
    """Reconcile plate claims after firing.

    * A planned board that fired keeps its slot claim.
    * The planned board of a substituted slot is freed (its slot claim released).
    * A substitute board that fired becomes a slot claim on the slot it served;
      its old substitute claim (on the owning slot) is released first.
    * Every substitute board that did not fire releases its substitute claim.
    """
    fired_board_by_slot = {slot_id: choice["plate_id"] for slot_id, choice in plan.items()}
    substituted_slots = {slot_id for slot_id, choice in plan.items()
                         if choice["origin"] == SlotOrigin.SUBSTITUTED.value}
    owner_of_board = {board: owner for owner, board in substitutes.items()}

    for slot in occupied:
        if slot["id"] in substituted_slots:
            store.release_slot_claim(conn, slot["id"])

    for slot_id, choice in plan.items():
        if choice["origin"] != SlotOrigin.SUBSTITUTED.value:
            continue
        board = choice["plate_id"]
        owner = owner_of_board.get(board)
        if owner is not None:
            store.release_substitute_claim(conn, owner)
        store.claim_plate(conn, run_id, schedule_id, board, "slot", slot_id=slot_id)

    fired_boards = set(fired_board_by_slot.values())
    for owner, board in substitutes.items():
        if board not in fired_boards:
            store.release_substitute_claim(conn, owner)

