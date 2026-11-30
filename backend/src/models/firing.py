"""Persistence for firing-slot scheduling: schedules, slots, submissions, and the
plate-claim ledger that makes one board occupy at most one place per kiln run.
"""
from uuid import uuid4

from psycopg.types.json import Jsonb


SCHEDULE_COLUMNS = "id, run_id, name, minimum_mpa, created_by, created_at"
SLOT_COLUMNS = (
    "id, schedule_id, position, plate_id, status, predicted_bending_mpa, "
    "predictive_lower_mpa, predictive_upper_mpa, fired_plate_id, origin, "
    "fired_mean_mpa, fired_lower_mpa, fired_upper_mpa, fired_at, created_at"
)
SUBMISSION_COLUMNS = (
    "id, schedule_id, request_key, plate_id, status, expected_width_reduction, "
    "measured_bending_mpa, confirmed_at, measured_at, created_by"
)
CLAIM_COLUMNS = "id, schedule_id, plate_id, kind, slot_id, submission_id, released_at, created_at"
RECEIPT_COLUMNS = (
    "id, schedule_id, request_key, dataset_sha256, fired_planned, fired_substituted, "
    "held, snapshot, created_by, created_at"
)


# --- Schedules -------------------------------------------------------------

def create_schedule(conn, run_id, name, minimum_mpa, actor_id):
    return conn.execute(
        f"""INSERT INTO firing_schedules(id,run_id,name,minimum_mpa,created_by)
        VALUES (%s,%s,%s,%s,%s) ON CONFLICT(run_id,name) DO NOTHING RETURNING {SCHEDULE_COLUMNS}""",
        (uuid4(), run_id, name, minimum_mpa, actor_id),
    ).fetchone()


def schedule_by_name(conn, run_id, name, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"SELECT {SCHEDULE_COLUMNS} FROM firing_schedules WHERE run_id=%s AND name=%s{suffix}",
        (run_id, name),
    ).fetchone()


def retrieve_schedule(conn, schedule_id, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"SELECT {SCHEDULE_COLUMNS} FROM firing_schedules WHERE id=%s{suffix}",
        (schedule_id,),
    ).fetchone()


def list_schedules(conn, run_id, limit, offset):
    return conn.execute(
        f"SELECT {SCHEDULE_COLUMNS} FROM firing_schedules WHERE run_id=%s "
        "ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (run_id, limit, offset),
    ).fetchall()


# --- Slots -----------------------------------------------------------------

def insert_slot(conn, schedule_id, position, plate_id, estimate, lower, upper):
    return conn.execute(
        f"""INSERT INTO firing_slots(id,schedule_id,position,plate_id,predicted_bending_mpa,
            predictive_lower_mpa,predictive_upper_mpa)
        VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING {SLOT_COLUMNS}""",
        (uuid4(), schedule_id, position, plate_id, estimate, lower, upper),
    ).fetchone()


def retrieve_slot(conn, slot_id, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"SELECT {SLOT_COLUMNS} FROM firing_slots WHERE id=%s{suffix}", (slot_id,),
    ).fetchone()


def slots_for(conn, schedule_id, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"SELECT {SLOT_COLUMNS} FROM firing_slots WHERE schedule_id=%s "
        f"ORDER BY position, id{suffix}",
        (schedule_id,),
    ).fetchall()


def occupied_slots(conn, schedule_id, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"SELECT {SLOT_COLUMNS} FROM firing_slots WHERE schedule_id=%s AND status='occupied' "
        f"ORDER BY position, id{suffix}",
        (schedule_id,),
    ).fetchall()


def fire_slot(conn, slot_id, plate_id, origin, mean, lower, upper):
    return conn.execute(
        """UPDATE firing_slots SET status='fired', fired_plate_id=%s, origin=%s,
            fired_mean_mpa=%s, fired_lower_mpa=%s, fired_upper_mpa=%s, fired_at=now()
        WHERE id=%s AND status='occupied' RETURNING """ + SLOT_COLUMNS,
        (plate_id, origin, mean, lower, upper, slot_id),
    ).fetchone()


# --- Submissions -----------------------------------------------------------

def insert_submission(conn, schedule_id, plate_id, reduction, actor_id, key):
    return conn.execute(
        f"""INSERT INTO firing_submissions(id,schedule_id,request_key,plate_id,
            expected_width_reduction,created_by)
        VALUES (%s,%s,%s,%s,%s,%s) RETURNING {SUBMISSION_COLUMNS}""",
        (uuid4(), schedule_id, key, plate_id, reduction, actor_id),
    ).fetchone()


def submission_by_key(conn, schedule_id, key, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"SELECT {SUBMISSION_COLUMNS} FROM firing_submissions "
        f"WHERE schedule_id=%s AND request_key=%s{suffix}",
        (schedule_id, key),
    ).fetchone()


def retrieve_submission(conn, submission_id, lock=False):
    suffix = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"SELECT {SUBMISSION_COLUMNS} FROM firing_submissions WHERE id=%s{suffix}",
        (submission_id,),
    ).fetchone()


def list_submissions(conn, schedule_id):
    return conn.execute(
        f"SELECT {SUBMISSION_COLUMNS} FROM firing_submissions WHERE schedule_id=%s "
        "ORDER BY confirmed_at, id",
        (schedule_id,),
    ).fetchall()


def measure_submission(conn, submission_id, value):
    return conn.execute(
        """UPDATE firing_submissions SET status='measured', measured_bending_mpa=%s,
            measured_at=now()
        WHERE id=%s AND status='submitted' RETURNING """ + SUBMISSION_COLUMNS,
        (value, submission_id),
    ).fetchone()


# --- Plate claims ----------------------------------------------------------

def claim_plate(conn, run_id, schedule_id, plate_id, kind, slot_id=None, submission_id=None):
    """Insert an active claim; the partial unique index rejects a second live claim
    for the same plate within the same kiln run (across schedules)."""
    return conn.execute(
        f"""INSERT INTO plate_claims(id,run_id,schedule_id,plate_id,kind,slot_id,submission_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING {CLAIM_COLUMNS}""",
        (uuid4(), run_id, schedule_id, plate_id, kind, slot_id, submission_id),
    ).fetchone()


def release_slot_claim(conn, slot_id):
    conn.execute(
        "UPDATE plate_claims SET released_at=now() "
        "WHERE kind='slot' AND slot_id=%s AND released_at IS NULL",
        (slot_id,),
    )


def release_substitute_claim(conn, slot_id):
    conn.execute(
        "UPDATE plate_claims SET released_at=now() "
        "WHERE kind='substitute' AND slot_id=%s AND released_at IS NULL",
        (slot_id,),
    )


def claim_plates_by_kind(conn, run_id, kind):
    return {row["plate_id"] for row in conn.execute(
        "SELECT plate_id FROM plate_claims WHERE run_id=%s AND kind=%s AND released_at IS NULL",
        (run_id, kind),
    ).fetchall()}


def claimed_plates(conn, run_id):
    return {row["plate_id"] for row in conn.execute(
        "SELECT plate_id FROM plate_claims WHERE run_id=%s AND released_at IS NULL",
        (run_id,),
    ).fetchall()}


def active_substitutes(conn, schedule_id):
    """``{slot_id: plate_id}`` for the in-force substitute of each slot."""
    rows = conn.execute(
        "SELECT slot_id, plate_id FROM plate_claims "
        "WHERE schedule_id=%s AND kind='substitute' AND released_at IS NULL",
        (schedule_id,),
    ).fetchall()
    return {row["slot_id"]: row["plate_id"] for row in rows}


# --- Firing receipts -------------------------------------------------------

def insert_receipt(conn, schedule_id, key, sha, fired_planned, fired_substituted,
                   held, snapshot, actor_id):
    return conn.execute(
        f"""INSERT INTO firing_receipts(id,schedule_id,request_key,dataset_sha256,
            fired_planned,fired_substituted,held,snapshot,created_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(schedule_id,request_key) DO NOTHING RETURNING {RECEIPT_COLUMNS}""",
        (uuid4(), schedule_id, key, sha, Jsonb(fired_planned), Jsonb(fired_substituted),
         Jsonb(held), Jsonb(snapshot), actor_id),
    ).fetchone()


def receipt_by_key(conn, schedule_id, key):
    return conn.execute(
        f"SELECT {RECEIPT_COLUMNS} FROM firing_receipts WHERE schedule_id=%s AND request_key=%s",
        (schedule_id, key),
    ).fetchone()


def retrieve_receipt(conn, receipt_id):
    return conn.execute(
        f"SELECT {RECEIPT_COLUMNS} FROM firing_receipts WHERE id=%s", (receipt_id,),
    ).fetchone()


def latest_receipt(conn, schedule_id):
    return conn.execute(
        f"SELECT {RECEIPT_COLUMNS} FROM firing_receipts WHERE schedule_id=%s "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (schedule_id,),
    ).fetchone()


def list_receipts(conn, schedule_id):
    return conn.execute(
        f"SELECT {RECEIPT_COLUMNS} FROM firing_receipts WHERE schedule_id=%s "
        "ORDER BY created_at DESC, id DESC",
        (schedule_id,),
    ).fetchall()
