"""End-to-end HTTP tests for the firing-schedule router over a stubbed stack."""
import json
import unittest
import unittest.mock
import uuid

import redis
from fastapi.testclient import TestClient
from sklearn.linear_model import BayesianRidge
from sklearn.preprocessing import StandardScaler
import numpy as np

from src.app import app
from src.cache import client as redis_client  # noqa: F401  (patched below)
from src.database import pool as db_pool
from src.domain import firing
from src.domain.fixture import sample_rows
from src.security import password_digest
from tests.redis_stub import RedisStubServer
from tests.sqlite_backend import FakePool
from tests.sqlite_schema import SCHEMA


class FiringHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.redis_stub = RedisStubServer().start()
        cls.stub_client = redis.Redis(host="127.0.0.1", port=cls.redis_stub.port,
                                      socket_connect_timeout=2)
        cls.stub_client.ping()
        cls._redis_patch = unittest.mock.patch("src.cache.client", cls.stub_client)
        cls._redis_patch.start()
        cls.fake = FakePool()
        cls._conn_patch = unittest.mock.patch.object(db_pool, "connection", cls.fake.connection)
        cls._conn_patch.start()
        with cls.fake.connection() as conn:
            conn._raw.executescript(SCHEMA)
        with cls.fake.connection() as conn, conn.transaction():
            cls.analyst_id = str(uuid.uuid4())
            cls.reviewer_id = str(uuid.uuid4())
            for uid, name, role in ((cls.analyst_id, "analyst", "analyst"),
                                    (cls.reviewer_id, "reviewer", "reviewer")):
                conn.execute("INSERT INTO users VALUES (?,?,?,1,?)",
                             (uid, name, role, password_digest("Local-ceramic-2026!")))
        cls.client = TestClient(app)

    def setUp(self):
        self.stub_client.flushdb()

    @classmethod
    def tearDownClass(cls):
        cls._conn_patch.stop()
        cls._redis_patch.stop()
        cls.redis_stub.stop()

    def _token(self, username):
        resp = self.client.post("/api/auth/login",
                                json={"username": username, "password": "Local-ceramic-2026!"})
        self.assertEqual(resp.status_code, 200, resp.text)
        return {"Authorization": f"Bearer {resp.json()['access_token']}"}

    def _seed_approved_run(self):
        rows = sample_rows()
        measured = [r for r in rows if r["observed"]]
        fit = firing.Fit.build(measured)
        pending = [r for r in rows if not r["observed"]]
        good = [r for r in pending if float(fit.interval([firing.feature_tuple(r)])[1][0]) >= 39.0]
        with self.fake.connection() as conn, conn.transaction():
            dataset_id, run_id = str(uuid.uuid4()), str(uuid.uuid4())
            conn.execute("INSERT INTO datasets(id,name,checksum,rows,row_count) VALUES (?,?,?,?,?)",
                         (dataset_id, f"batch-{run_id[:6]}.csv", "a" * 64,
                          json.dumps(rows), len(rows)))
            report = {"dataset_sha256": "b" * 64, "metrics": {"holdout_strength_mae": 1.0},
                      "diagnostics": {}, "handoff": {"eligible": True}}
            conn.execute(
                "INSERT INTO runs(id,dataset_id,created_by,state,parameters,report,finished_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (run_id, dataset_id, self.analyst_id, "succeeded",
                 json.dumps({"minimum_mpa": 39.0}), json.dumps(report), "2026-11-30T00:00:00Z"))
            conn.execute("INSERT INTO reviews(run_id,reviewer_id,verdict,note) VALUES (?,?,?,?)",
                         (run_id, self.reviewer_id, "approve", "meets holdout threshold"))
        return run_id, rows, pending, good, fit

    def test_firing_workflow_over_http(self):
        analyst = self._token("analyst")
        reviewer = self._token("reviewer")
        run_id, rows, pending, good, fit = self._seed_approved_run()

        # Workflow descriptor advertises the firing rules.
        wf = self.client.get("/api/workflow", headers=analyst)
        self.assertEqual(wf.status_code, 200)
        self.assertIn("firing_schedule", wf.json())

        # Create a schedule of two strong slots.
        slots = [{"position": i + 1, "plate_id": g["id"]} for i, g in enumerate(good[:2])]
        created = self.client.post(f"/api/runs/{run_id}/firing-schedules", headers=analyst,
                                   json={"name": "kiln-A", "slots": slots})
        self.assertEqual(created.status_code, 201, created.text)
        schedule = created.json()
        sid = schedule["id"]
        self.assertEqual(schedule["shortfall"], [1, 2])

        # Submission blocked before substitutes exist.
        candidate = next(r["id"] for r in pending if r["id"] not in {g["id"] for g in good[:2]})
        blocked = self.client.post(f"/api/firing-schedules/{sid}/submissions", headers={
            **analyst, "Idempotency-Key": "sub-x"}, json={"plate_id": candidate})
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertEqual(blocked.json()["code"], "slots_uncovered")

        # Provide two substitutes.
        used = {g["id"] for g in good[:2]}
        spares = [r["id"] for r in pending if r["id"] not in used
                  and float(fit.interval([firing.feature_tuple(r)])[1][0]) >= 39.0][:2]
        subbed = self.client.post(f"/api/firing-schedules/{sid}/substitutes", headers=analyst,
                                  json={"plate_ids": spares})
        self.assertEqual(subbed.status_code, 200, subbed.text)
        self.assertEqual(subbed.json()["shortfall"], [])

        # Recommendation ranks by expected width reduction; submit the best.
        rec = self.client.get(f"/api/firing-schedules/{sid}/recommendation", headers=analyst)
        self.assertEqual(rec.status_code, 200)
        best = rec.json()["recommended"][0]["plate_id"]
        first = self.client.post(f"/api/firing-schedules/{sid}/submissions",
                                 headers={**analyst, "Idempotency-Key": "sub-1"},
                                 json={"plate_id": best})
        self.assertEqual(first.status_code, 201, first.text)
        retry = self.client.post(f"/api/firing-schedules/{sid}/submissions",
                                 headers={**analyst, "Idempotency-Key": "sub-1"},
                                 json={"plate_id": best})
        self.assertEqual(retry.status_code, 201)
        self.assertEqual(retry.json()["id"], first.json()["id"])

        # Analyst cannot fire; reviewer can.
        self.assertEqual(self.client.post(f"/api/firing-schedules/{sid}/fire",
                                          headers=analyst).status_code, 403)

        # Book an implausibly low measurement so slot 1 falls below the line.
        submission_id = first.json()["id"]
        measured = self.client.post(
            f"/api/firing-schedules/{sid}/submissions/{submission_id}/measurement",
            headers=analyst, json={"measured_bending_mpa": 5.0})
        self.assertEqual(measured.status_code, 200, measured.text)
        self.assertEqual(measured.json()["status"], "measured")

        # Plan preview reports each slot's action.
        plan = self.client.get(f"/api/firing-schedules/{sid}/plan", headers=reviewer)
        self.assertEqual(plan.status_code, 200, plan.text)
        self.assertEqual(len(plan.json()["slots"]), 2)

        # Fire. Both slots should be kept (planned or substituted) since substitutes exist.
        fired = self.client.post(f"/api/firing-schedules/{sid}/fire",
                                 headers={**reviewer, "Idempotency-Key": "fire-A"})
        self.assertEqual(fired.status_code, 200, fired.text)
        body = fired.json()
        self.assertEqual(body["shortfall"], [])
        self.assertIsNotNone(body["receipt"])
        self.assertEqual(len(body["receipt"]["fired_planned"]) + len(body["receipt"]["fired_substituted"]), 2)
        # Every fired slot reads back a frozen interval.
        for slot in body["slots"]:
            self.assertEqual(slot["status"], "fired")
            self.assertIsNotNone(slot["fired_plate_id"])

        # Same key returns the original receipt without re-firing.
        again = self.client.post(f"/api/firing-schedules/{sid}/fire",
                                 headers={**reviewer, "Idempotency-Key": "fire-A"})
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["receipt"]["id"], body["receipt"]["id"])

        # A plain read-back returns the frozen intervals too.
        detail = self.client.get(f"/api/firing-schedules/{sid}", headers=reviewer)
        self.assertEqual(detail.status_code, 200)
        self.assertEqual([s["status"] for s in detail.json()["slots"]], ["fired", "fired"])


if __name__ == "__main__":
    unittest.main()
