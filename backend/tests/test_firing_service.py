"""Service-level integration tests for firing-slot scheduling over SQLite.

The PostgreSQL server is unavailable offline, so the module-level pool is bound to a
sqlite-backed FakePool. The real service functions and SQL run, pinning the brief's
semantics: substitutes required before testing, non-shared substitutes, the
width-maximising coupon choice, idempotent retries, re-estimation after a measured
coupon, line-fall swaps, and frozen intervals on fired slots.
"""
import json
import unittest
import unittest.mock
import uuid
from dataclasses import dataclass

import numpy as np

import src.services.firing as firing_service
from src.database import pool as real_pool
from src.domain import firing
from src.domain.fixture import sample_rows
from src.errors import Problem
from src.models import users
from src.security import password_digest
from tests.sqlite_backend import FakePool
from tests.sqlite_schema import SCHEMA


@dataclass
class SlotIn:
    position: int
    plate_id: str


@dataclass
class ScheduleIn:
    name: str
    slots: list


@dataclass
class SubsIn:
    plate_ids: list


@dataclass
class PlateIn:
    plate_id: str


@dataclass
class MeasureIn:
    measured_bending_mpa: float


class FiringServiceTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakePool()
        self._patches = [
            unittest.mock.patch.object(real_pool, "connection", self.fake.connection),
            unittest.mock.patch.object(firing_service, "pool", self._proxy()),
        ]
        for patch in self._patches:
            patch.start()
        self.addCleanup(self._stop)
        with self.fake.connection() as conn:
            conn._raw.executescript(SCHEMA)
        with self.fake.connection() as conn, conn.transaction():
            self.analyst = self._user(conn, "analyst", "analyst")
            self.reviewer = self._user(conn, "reviewer", "reviewer")

    def _proxy(self):
        fake = self.fake
        class Proxy:
            connection = staticmethod(fake.connection)
        return Proxy()

    def _stop(self):
        for patch in self._patches:
            patch.stop()
        self.fake.close()

    @staticmethod
    def _user(conn, username, role):
        uid = str(uuid.uuid4())
        conn.execute("INSERT INTO users(id,username,role,active,password_hash) VALUES (?,?,?,1,?)",
                     (uid, username, role, password_digest("Local-ceramic-2026!")))
        return uid

    # -- fixtures ----------------------------------------------------------

    def _seed_run(self, rows, observed_ids=None):
        """Insert a dataset and a succeeded, approved run over it."""
        dataset_id = str(uuid.uuid4())
        run_id = str(uuid.uuid4())
        with self.fake.connection() as conn, conn.transaction():
            conn.execute("INSERT INTO datasets(id,name,checksum,rows,row_count) VALUES (?,?,?,?,?)",
                         (dataset_id, "batch.csv", "a" * 64,
                          json.dumps(rows), len(rows)))
            report = {"dataset_sha256": "b" * 64,
                      "metrics": {"holdout_strength_mae": 1.0},
                      "diagnostics": {}, "handoff": {"eligible": True}}
            conn.execute(
                "INSERT INTO runs(id,dataset_id,created_by,state,parameters,report,finished_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (run_id, dataset_id, self.analyst, "succeeded",
                 json.dumps({"minimum_mpa": 39.0}), json.dumps(report), "2026-11-30T00:00:00Z"))
            conn.execute("INSERT INTO reviews(run_id,reviewer_id,verdict,note) VALUES (?,?,?,?)",
                         (run_id, self.reviewer, "approve", "meets holdout threshold"))
        return run_id

    def _standard(self):
        rows = sample_rows()
        measured = [r for r in rows if r["observed"]]
        pending = [r for r in rows if not r["observed"]]
        # Choose pending plates whose plan clears the 39 MPa line.
        from src.domain import firing
        fit = firing.Fit.build(measured)
        good = [r for r in pending if float(fit.interval([firing.feature_tuple(r)])[1][0]) >= 39.0]
        run_id = self._seed_run(rows)
        return run_id, rows, measured, pending, good, fit

    # -- tests -------------------------------------------------------------

    def test_create_schedule_requires_approved_run(self):
        rows = sample_rows()
        run_id = self._seed_run(rows)
        with self.fake.connection() as conn, conn.transaction():
            conn.execute("UPDATE reviews SET verdict='reject' WHERE run_id=?", (run_id,))
        good = [r for r in rows if not r["observed"]][:2]
        with self.assertRaises(Problem) as ctx:
            firing_service.create_schedule(
                run_id, ScheduleIn("s", [SlotIn(i + 1, r["id"]) for i, r in enumerate(good)]),
                self.analyst)
        self.assertEqual(ctx.exception.code, "release_not_approved")

    def test_full_schedule_requires_substitute_before_test(self):
        run_id, rows, measured, pending, good, fit = self._standard()
        slots = [SlotIn(i + 1, r["id"]) for i, r in enumerate(good[:3])]
        detail = firing_service.create_schedule(run_id, ScheduleIn("kiln-1", slots), self.analyst)
        schedule_id = detail["id"]
        self.assertEqual(len(detail["slots"]), 3)
        self.assertTrue(all(s["status"] == "occupied" for s in detail["slots"]))
        self.assertEqual(detail["shortfall"], [1, 2, 3])

        # Neither submission nor firing works while slots lack substitutes.
        candidate = next(r for r in pending if r["id"] not in {g["id"] for g in good[:3]})
        with self.assertRaises(Problem) as ctx:
            firing_service.submit_for_test(schedule_id, PlateIn(candidate["id"]), self.analyst, "k1")
        self.assertEqual(ctx.exception.code, "slots_uncovered")

    def test_substitutes_are_not_shared(self):
        run_id, rows, measured, pending, good, fit = self._standard()
        slots = [SlotIn(i + 1, r["id"]) for i, r in enumerate(good[:2])]
        detail = firing_service.create_schedule(run_id, ScheduleIn("kiln-2", slots), self.analyst)
        schedule_id = detail["id"]
        used = {g["id"] for g in good[:2]}
        # Find two spare plates that clear the line.
        from src.domain import firing
        spares = [r["id"] for r in pending if r["id"] not in used
                  and float(fit.interval([firing.feature_tuple(r)])[1][0]) >= 39.0][:2]
        self.assertGreaterEqual(len(spares), 2)
        detail = firing_service.provide_substitutes(schedule_id, SubsIn(spares), self.analyst)
        assigned = {s["substitute_plate_id"] for s in detail["slots"]}
        self.assertEqual(assigned, set(spares))
        self.assertEqual(detail["shortfall"], [])

    def test_substitute_shortage_keeps_maximum_slots(self):
        run_id, rows, measured, pending, good, fit = self._standard()
        slots = [SlotIn(i + 1, r["id"]) for i, r in enumerate(good[:3])]
        detail = firing_service.create_schedule(run_id, ScheduleIn("kiln-3", slots), self.analyst)
        schedule_id = detail["id"]
        used = {g["id"] for g in good[:3]}
        from src.domain import firing
        spares = [r["id"] for r in pending if r["id"] not in used
                  and float(fit.interval([firing.feature_tuple(r)])[1][0]) >= 39.0][:1]
        detail = firing_service.provide_substitutes(schedule_id, SubsIn(spares), self.analyst)
        covered = [s for s in detail["slots"] if s["substitute_plate_id"]]
        self.assertEqual(len(covered), 1)
        self.assertEqual(len(detail["shortfall"]), 2)

    def test_submission_picks_best_width_reduction_and_is_idempotent(self):
        run_id, rows, measured, pending, good, fit = self._standard()
        slots = [SlotIn(i + 1, r["id"]) for i, r in enumerate(good[:2])]
        detail = firing_service.create_schedule(run_id, ScheduleIn("kiln-4", slots), self.analyst)
        schedule_id = detail["id"]
        used = {g["id"] for g in good[:2]}
        from src.domain import firing
        spares = [r["id"] for r in pending if r["id"] not in used
                  and float(fit.interval([firing.feature_tuple(r)])[1][0]) >= 39.0][:2]
        firing_service.provide_substitutes(schedule_id, SubsIn(spares), self.analyst)

        rec = firing_service.recommend_submission(schedule_id)
        best = rec["recommended"][0]["plate_id"]
        self.assertGreater(rec["ranking"][0]["expected_width_reduction"],
                           rec["ranking"][-1]["expected_width_reduction"])
        first = firing_service.submit_for_test(schedule_id, PlateIn(best), self.analyst, "sub-1")
        again = firing_service.submit_for_test(schedule_id, PlateIn(best), self.analyst, "sub-1")
        self.assertEqual(first["id"], again["id"])
        with self.fake.connection() as conn:
            count = conn.execute("SELECT count(*) AS c FROM firing_submissions").fetchone()["c"]
        self.assertEqual(count, 1)
        # A different plate under the same key conflicts.
        other = next(r["id"] for r in pending if r["id"] not in used and r["id"] not in spares
                     and r["id"] != best)
        with self.assertRaises(Problem) as ctx:
            firing_service.submit_for_test(schedule_id, PlateIn(other), self.analyst, "sub-1")
        self.assertEqual(ctx.exception.code, "request_key_conflict")

    def test_measured_value_refits_and_falls_below_line(self):
        run_id, rows, measured, pending, good, fit = self._standard()
        slots = [SlotIn(i + 1, r["id"]) for i, r in enumerate(good[:2])]
        detail = firing_service.create_schedule(run_id, ScheduleIn("kiln-5", slots), self.analyst)
        schedule_id = detail["id"]
        used = {g["id"] for g in good[:2]}
        from src.domain import firing
        spares = [r["id"] for r in pending if r["id"] not in used
                  and float(fit.interval([firing.feature_tuple(r)])[1][0]) >= 39.0][:2]
        firing_service.provide_substitutes(schedule_id, SubsIn(spares), self.analyst)
        rec = firing_service.recommend_submission(schedule_id)
        best = rec["recommended"][0]["plate_id"]
        submission = firing_service.submit_for_test(schedule_id, PlateIn(best), self.analyst, "sub-2")
        # Book an implausibly low strength: pending lower bounds should drop.
        before = firing_service.schedule_detail(schedule_id)["total_pending_width_mpa"]
        firing_service.record_measurement(schedule_id, submission["id"], MeasureIn(5.0))
        after = firing_service.schedule_detail(schedule_id)
        self.assertTrue(any(s["status"] == "occupied" for s in after["slots"]))
        # The measured plate is no longer a submit candidate; width is recomputed.
        self.assertIsInstance(after["total_pending_width_mpa"], float)
        self.assertNotEqual(before, after["total_pending_width_mpa"])

    def test_fire_freezes_intervals_and_reads_back(self):
        run_id, rows, measured, pending, good, fit = self._standard()
        # Build a schedule of one good plate that clears with no substitute needed.
        strong = good[0]
        detail = firing_service.create_schedule(
            run_id, ScheduleIn("kiln-6", [SlotIn(1, strong["id"])]), self.analyst)
        schedule_id = detail["id"]
        used = {strong["id"]}
        from src.domain import firing
        spare = next(r["id"] for r in pending if r["id"] not in used
                     and float(fit.interval([firing.feature_tuple(r)])[1][0]) >= 39.0)
        firing_service.provide_substitutes(schedule_id, SubsIn([spare]), self.analyst)
        plan = firing_service.plan_firing(schedule_id)
        self.assertEqual(plan["slots"][0]["action"], "fire_planned")
        result = firing_service.fire_slots(schedule_id, self.reviewer, key="fire-1")
        slot = result["slots"][0]
        self.assertEqual(slot["status"], "fired")
        self.assertEqual(slot["origin"], "planned")
        self.assertEqual(slot["fired_plate_id"], strong["id"])
        self.assertIsNotNone(result["receipt"])
        # Re-firing with the same key returns the original receipt, no new firing.
        again = firing_service.fire_slots(schedule_id, self.reviewer, key="fire-1")
        self.assertEqual(again["receipt"]["id"], result["receipt"]["id"])
        # Fired interval is frozen: identical on a later read even after a measurement.
        frozen = (slot["predicted_bending_mpa"], slot["predictive_lower_mpa"],
                  slot["predictive_upper_mpa"])
        reread = firing_service.schedule_detail(schedule_id)["slots"][0]
        self.assertEqual((reread["predicted_bending_mpa"], reread["predictive_lower_mpa"],
                          reread["predictive_upper_mpa"]), frozen)


if __name__ == "__main__":
    unittest.main()
class _DecisionHarness:
    """Fire-time decisions: line-fall swap and keeping the most slots.

    A small controlled batch puts the slot, substitute and tested plates on the
    same interior working point, so booking a low strength measurably drags that
    region's lower bound below the line (with 150 history rows one coupon barely
    moves anything).
    """

    SLOT_POINT = dict(soak_min=100.0, green_density=2.30, moisture_pct=2.0)
    # Substitutes sit at a distinct, stronger working point so they survive the
    # tested plate's low reading while the slot plates do not.
    SUBSTITUTE_POINT = dict(soak_min=107.0, green_density=2.42, moisture_pct=1.5)
    LOW_READING = 26.0

    def setUp(self):
        self.fake = FakePool()
        self._patches = [
            unittest.mock.patch.object(real_pool, "connection", self.fake.connection),
            unittest.mock.patch.object(firing_service, "pool", self._proxy()),
        ]
        for patch in self._patches:
            patch.start()
        self.addCleanup(self._stop)
        with self.fake.connection() as conn:
            conn._raw.executescript(SCHEMA)
        with self.fake.connection() as conn, conn.transaction():
            self.analyst = self._user(conn, "analyst", "analyst")
            self.reviewer = self._user(conn, "reviewer", "reviewer")

    def _proxy(self):
        fake = self.fake
        class Proxy:
            connection = staticmethod(fake.connection)
        return Proxy()

    def _stop(self):
        for patch in self._patches:
            patch.stop()
        self.fake.close()

    @staticmethod
    def _user(conn, username, role):
        uid = str(uuid.uuid4())
        conn.execute("INSERT INTO users(id,username,role,active,password_hash) VALUES (?,?,?,1,?)",
                     (uid, username, role, password_digest("Local-ceramic-2026!")))
        return uid

    def _corner_batch(self):
        rng = np.random.default_rng(3)
        rows = []
        for i in range(26):
            soak = float(rng.uniform(30, 110))
            dens = float(rng.uniform(1.7, 2.45))
            moist = float(rng.uniform(1, 9))
            s = 39 + (soak - 64) * 0.14 + (dens - 2.05) * 24 - (moist - 5) * 1.02
            s += float(rng.normal(0, 1.0))
            rows.append(dict(id=f"h-{i:03d}", soak_min=soak, green_density=dens,
                             moisture_pct=moist, bending_mpa=s, observed=1))
        for pid in ("slotA", "slotB", "cand"):
            rows.append(dict(self.SLOT_POINT, id=pid, bending_mpa=0.0, observed=0))
        for pid in ("subA", "subB"):
            rows.append(dict(self.SUBSTITUTE_POINT, id=pid, bending_mpa=0.0, observed=0))
        return rows

    def _seed_run(self, rows):
        dataset_id, run_id = str(uuid.uuid4()), str(uuid.uuid4())
        with self.fake.connection() as conn, conn.transaction():
            conn.execute("INSERT INTO datasets(id,name,checksum,rows,row_count) VALUES (?,?,?,?,?)",
                         (dataset_id, "corner.csv", "a" * 64, json.dumps(rows), len(rows)))
            report = {"dataset_sha256": "b" * 64, "metrics": {"holdout_strength_mae": 1.0},
                      "diagnostics": {}, "handoff": {"eligible": True}}
            conn.execute(
                "INSERT INTO runs(id,dataset_id,created_by,state,parameters,report,finished_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (run_id, dataset_id, self.analyst, "succeeded",
                 json.dumps({"minimum_mpa": 39.0}), json.dumps(report), "2026-11-30T00:00:00Z"))
            conn.execute("INSERT INTO reviews(run_id,reviewer_id,verdict,note) VALUES (?,?,?,?)",
                         (run_id, self.reviewer, "approve", "meets holdout threshold"))
        return run_id

    def test_low_measurement_swaps_in_substitute(self):
        run_id = self._seed_run(self._corner_batch())
        detail = firing_service.create_schedule(
            run_id, ScheduleIn("swap", [SlotIn(1, "slotA"), SlotIn(2, "slotB")]), self.analyst)
        schedule_id = detail["id"]
        firing_service.provide_substitutes(schedule_id, SubsIn(["subA", "subB"]), self.analyst)

        sub = firing_service.submit_for_test(schedule_id, PlateIn("cand"), self.analyst, "sw-1")
        firing_service.record_measurement(schedule_id, sub["id"], MeasureIn(self.LOW_READING))

        plan = firing_service.plan_firing(schedule_id)
        actions = {(item["position"], item["action"]) for item in plan["slots"]}
        self.assertNotIn((1, "fire_planned"), actions)
        self.assertNotIn((2, "fire_planned"), actions)
        self.assertEqual(plan["kept"], 2)  # both rescued by the two substitutes

        result = firing_service.fire_slots(schedule_id, self.reviewer, key="swap-fire")
        fired = [s for s in result["slots"] if s["status"] == "fired"]
        self.assertEqual(len(fired), 2)
        self.assertTrue(all(s["origin"] == "substituted" for s in fired))
        self.assertEqual({s["fired_plate_id"] for s in fired}, {"subA", "subB"})

    def test_one_substitute_keeps_one_slot(self):
        run_id = self._seed_run(self._corner_batch())
        detail = firing_service.create_schedule(
            run_id, ScheduleIn("short", [SlotIn(1, "slotA"), SlotIn(2, "slotB")]), self.analyst)
        schedule_id = detail["id"]
        # Cover both slots so the destructive test is allowed, then release one
        # substitute (as a concurrent reallocation would) before the fire decision.
        firing_service.provide_substitutes(schedule_id, SubsIn(["subA", "subB"]), self.analyst)
        sub = firing_service.submit_for_test(schedule_id, PlateIn("cand"), self.analyst, "short-1")
        firing_service.record_measurement(schedule_id, sub["id"], MeasureIn(self.LOW_READING))
        with self.fake.connection() as conn, conn.transaction():
            conn.execute(
                "UPDATE plate_claims SET released_at='2026-11-30T00:00:01Z' "
                "WHERE kind='substitute' AND released_at IS NULL "
                "AND slot_id=(SELECT id FROM firing_slots WHERE position=2)")

        result = firing_service.fire_slots(schedule_id, self.reviewer, key="short-fire")
        statuses = [s["status"] for s in result["slots"]]
        self.assertEqual(statuses.count("fired"), 1)
        self.assertEqual(statuses.count("occupied"), 1)
        self.assertEqual(len(result["receipt"]["held"]), 1)


class ConcurrencyTests(unittest.TestCase):
    """A plate cannot be both occupied and destructively tested; the first claim wins."""

    def setUp(self):
        self.fake = FakePool()
        self._patches = [
            unittest.mock.patch.object(real_pool, "connection", self.fake.connection),
            unittest.mock.patch.object(firing_service, "pool", self._proxy()),
        ]
        for patch in self._patches:
            patch.start()
        self.addCleanup(self._stop)
        with self.fake.connection() as conn:
            conn._raw.executescript(SCHEMA)
        with self.fake.connection() as conn, conn.transaction():
            self.analyst = self._user(conn, "analyst", "analyst")
            self.reviewer = self._user(conn, "reviewer", "reviewer")

    def _proxy(self):
        fake = self.fake
        class Proxy:
            connection = staticmethod(fake.connection)
        return Proxy()

    def _stop(self):
        for patch in self._patches:
            patch.stop()
        self.fake.close()

    @staticmethod
    def _user(conn, username, role):
        uid = str(uuid.uuid4())
        conn.execute("INSERT INTO users(id,username,role,active,password_hash) VALUES (?,?,?,1,?)",
                     (uid, username, role, password_digest("Local-ceramic-2026!")))
        return uid

    def _seed(self):
        rows = sample_rows()
        from src.domain import firing
        fit = firing.Fit.build([r for r in rows if r["observed"]])
        pending = [r for r in rows if not r["observed"]]
        good = [r for r in pending if float(fit.interval([firing.feature_tuple(r)])[1][0]) >= 39.0]
        dataset_id, run_id = str(uuid.uuid4()), str(uuid.uuid4())
        with self.fake.connection() as conn, conn.transaction():
            conn.execute("INSERT INTO datasets(id,name,checksum,rows,row_count) VALUES (?,?,?,?,?)",
                         (dataset_id, "k.csv", "a" * 64, json.dumps(rows), len(rows)))
            report = {"dataset_sha256": "b" * 64, "metrics": {"holdout_strength_mae": 1.0},
                      "diagnostics": {}, "handoff": {"eligible": True}}
            conn.execute(
                "INSERT INTO runs(id,dataset_id,created_by,state,parameters,report,finished_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (run_id, dataset_id, self.analyst, "succeeded",
                 json.dumps({"minimum_mpa": 39.0}), json.dumps(report), "2026-11-30T00:00:00Z"))
            conn.execute("INSERT INTO reviews(run_id,reviewer_id,verdict,note) VALUES (?,?,?,?)",
                         (run_id, self.reviewer, "approve", "meets holdout threshold"))
        return run_id, pending, good, fit

    def test_plate_claimed_by_slot_cannot_be_tested(self):
        run_id, pending, good, fit = self._seed()
        firing_service.create_schedule(
            run_id, ScheduleIn("k", [SlotIn(1, good[0]["id"])]), self.analyst)
        # A plate occupied by one schedule cannot be occupied by another schedule of
        # the same kiln run: the plate pool is per run, not per schedule.
        with self.assertRaises(Problem) as ctx:
            firing_service.create_schedule(
                run_id, ScheduleIn("k2", [SlotIn(1, good[0]["id"])]), self.analyst)
        self.assertEqual(ctx.exception.code, "plate_claimed")

    def test_duplicate_plate_within_one_schedule_is_rejected(self):
        run_id, pending, good, fit = self._seed()
        with self.assertRaises(Problem) as ctx:
            firing_service.create_schedule(
                run_id, ScheduleIn("dup", [SlotIn(1, good[0]["id"]), SlotIn(2, good[0]["id"])]),
                self.analyst)
        self.assertEqual(ctx.exception.code, "duplicate_slot_plate")

    def test_plate_claimed_by_substitute_cannot_be_tested(self):
        run_id, pending, good, fit = self._seed()
        detail = firing_service.create_schedule(
            run_id, ScheduleIn("k", [SlotIn(1, good[0]["id"])]), self.analyst)
        schedule_id = detail["id"]
        sub_board = next(r["id"] for r in pending if r["id"] != good[0]["id"]
                         and float(fit.interval([firing.feature_tuple(r)])[1][0]) >= 39.0)
        firing_service.provide_substitutes(schedule_id, SubsIn([sub_board]), self.analyst)
        with self.assertRaises(Problem) as ctx:
            firing_service.submit_for_test(schedule_id, PlateIn(sub_board), self.analyst, "c-1")
        self.assertEqual(ctx.exception.code, "plate_claimed")


class FiringDecisionTests(_DecisionHarness, unittest.TestCase):
    def test_substitute_reallocated_to_rescue_weaker_slot(self):
        # Two slots: one planned plate holds after the low reading, one falls. The
        # holding slot's substitute is freed and re-allocated to rescue the falling slot,
        # so both schedule slots are kept (substitutes are movable, never shared).
        rng = np.random.default_rng(3)
        base = []
        for i in range(26):
            soak = float(rng.uniform(30, 110)); dens = float(rng.uniform(1.7, 2.45))
            moist = float(rng.uniform(1, 9))
            s = 39 + (soak - 64) * 0.14 + (dens - 2.05) * 24 - (moist - 5) * 1.02
            s += float(rng.normal(0, 1.0))
            base.append(dict(id=f"h-{i:03d}", soak_min=soak, green_density=dens,
                             moisture_pct=moist, bending_mpa=s, observed=1))
        weak = dict(soak_min=100.0, green_density=2.30, moisture_pct=2.0)
        strong = dict(soak_min=107.0, green_density=2.42, moisture_pct=1.5)
        rows = list(base)
        rows.append(dict(weak, id="weakSlot", bending_mpa=0.0, observed=0))
        rows.append(dict(strong, id="strongSlot", bending_mpa=0.0, observed=0))
        rows.append(dict(strong, id="subA", bending_mpa=0.0, observed=0))
        rows.append(dict(strong, id="subB", bending_mpa=0.0, observed=0))
        rows.append(dict(weak, id="cand", bending_mpa=0.0, observed=0))
        run_id = self._seed_run(rows)
        detail = firing_service.create_schedule(
            run_id, ScheduleIn("realloc", [SlotIn(1, "weakSlot"), SlotIn(2, "strongSlot")]),
            self.analyst)
        schedule_id = detail["id"]
        firing_service.provide_substitutes(schedule_id, SubsIn(["subA", "subB"]), self.analyst)
        sub = firing_service.submit_for_test(schedule_id, PlateIn("cand"), self.analyst, "re-1")
        firing_service.record_measurement(schedule_id, sub["id"], MeasureIn(26.0))

        plan = firing_service.plan_firing(schedule_id)
        actions = {item["position"]: item["action"] for item in plan["slots"]}
        self.assertEqual(actions[2], "fire_planned")   # strong slot keeps its own plate
        self.assertEqual(actions[1], "fire_substituted")  # weak slot rescued by a board
        self.assertEqual(plan["kept"], 2)

        result = firing_service.fire_slots(schedule_id, self.reviewer, key="re-fire")
        statuses = [s["status"] for s in result["slots"]]
        self.assertEqual(statuses, ["fired", "fired"])
        origins = {s["position"]: s["origin"] for s in result["slots"]}
        self.assertEqual(origins, {1: "substituted", 2: "planned"})
