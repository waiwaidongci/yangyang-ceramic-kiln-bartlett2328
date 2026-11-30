"""SQLite port of migrations 001 and 003 for service-level integration tests.

There is no PostgreSQL server in the offline test environment.  This schema
mirrors the constraints the firing-schedule service relies on (one live plate
claim per kiln, one live substitute per slot, idempotency keys, the fired-slot
state machine) so the real service functions run against a transactional SQL
database.
"""

SCHEMA = """
CREATE TABLE users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL CHECK (role IN ('analyst','reviewer','reader')),
    active INTEGER NOT NULL DEFAULT 1,
    password_hash TEXT NOT NULL
);
CREATE TABLE audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id TEXT REFERENCES users(id),
    action TEXT NOT NULL,
    resource TEXT NOT NULL,
    details TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE datasets (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    checksum TEXT NOT NULL,
    rows TEXT NOT NULL,
    row_count INTEGER NOT NULL,
    created_by TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE runs (
    id TEXT PRIMARY KEY,
    dataset_id TEXT NOT NULL REFERENCES datasets(id),
    created_by TEXT NOT NULL REFERENCES users(id),
    state TEXT NOT NULL DEFAULT 'queued',
    request_key TEXT,
    parameters TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    claim_token TEXT,
    lease_until TEXT,
    report TEXT,
    failure TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    finished_at TEXT,
    UNIQUE (created_by, request_key)
);
CREATE TABLE reviews (
    run_id TEXT PRIMARY KEY REFERENCES runs(id),
    reviewer_id TEXT NOT NULL REFERENCES users(id),
    verdict TEXT NOT NULL CHECK (verdict IN ('approve','reject')),
    note TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE firing_schedules (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    name TEXT NOT NULL,
    minimum_mpa REAL NOT NULL,
    created_by TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (run_id, name)
);
CREATE TABLE firing_slots (
    id TEXT PRIMARY KEY,
    schedule_id TEXT NOT NULL REFERENCES firing_schedules(id),
    position INTEGER NOT NULL,
    plate_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'occupied' CHECK (status IN ('occupied','fired')),
    predicted_bending_mpa REAL NOT NULL,
    predictive_lower_mpa REAL NOT NULL,
    predictive_upper_mpa REAL NOT NULL,
    fired_plate_id TEXT,
    origin TEXT CHECK (origin IN ('planned','substituted')),
    fired_mean_mpa REAL,
    fired_lower_mpa REAL,
    fired_upper_mpa REAL,
    fired_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (schedule_id, position)
);
CREATE TABLE firing_submissions (
    id TEXT PRIMARY KEY,
    schedule_id TEXT NOT NULL REFERENCES firing_schedules(id),
    request_key TEXT NOT NULL,
    plate_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'submitted' CHECK (status IN ('submitted','measured')),
    expected_width_reduction REAL NOT NULL,
    measured_bending_mpa REAL,
    confirmed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    measured_at TEXT,
    created_by TEXT NOT NULL REFERENCES users(id),
    UNIQUE (schedule_id, request_key)
);
CREATE TABLE plate_claims (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    schedule_id TEXT NOT NULL REFERENCES firing_schedules(id),
    plate_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('slot','submission','substitute')),
    slot_id TEXT REFERENCES firing_slots(id),
    submission_id TEXT REFERENCES firing_submissions(id),
    released_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE UNIQUE INDEX plate_claims_active_plate
    ON plate_claims (run_id, plate_id) WHERE released_at IS NULL;
CREATE UNIQUE INDEX plate_claims_active_substitute_slot
    ON plate_claims (slot_id) WHERE released_at IS NULL AND kind = 'substitute';
CREATE UNIQUE INDEX plate_claims_active_slot_claim
    ON plate_claims (slot_id) WHERE released_at IS NULL AND kind = 'slot';
CREATE TABLE firing_receipts (
    id TEXT PRIMARY KEY,
    schedule_id TEXT NOT NULL REFERENCES firing_schedules(id),
    request_key TEXT,
    dataset_sha256 TEXT NOT NULL,
    fired_planned TEXT NOT NULL,
    fired_substituted TEXT NOT NULL,
    held TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    created_by TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (schedule_id, request_key)
);
"""
