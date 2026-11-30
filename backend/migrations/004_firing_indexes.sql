-- 一块板在一个窑次里同时至多一条活占用（跨排程也唯一）。已开烧的板保留活占用，
-- 所以不会被再次排入或送检；只有被换下的原板、被换下的替补会在收尾时释放。
CREATE UNIQUE INDEX plate_claims_active_plate
    ON plate_claims (run_id, plate_id)
    WHERE released_at IS NULL;

-- 一个排程位在同一时刻至多一块在役替补；替补可调配但不可共用。
CREATE UNIQUE INDEX plate_claims_active_substitute_slot
    ON plate_claims (slot_id)
    WHERE released_at IS NULL AND kind = 'substitute';

-- 一个排程位的原板占用唯一（送检/替换不动它；开烧后仍保留）。
CREATE UNIQUE INDEX plate_claims_active_slot_claim
    ON plate_claims (slot_id)
    WHERE released_at IS NULL AND kind = 'slot';

CREATE INDEX firing_schedules_recent ON firing_schedules (created_at DESC, id DESC);
CREATE INDEX firing_slots_schedule ON firing_slots (schedule_id, position);
CREATE INDEX firing_slots_recent ON firing_slots (schedule_id, created_at DESC);
CREATE INDEX firing_submissions_schedule ON firing_submissions (schedule_id, confirmed_at);
CREATE INDEX plate_claims_schedule ON plate_claims (schedule_id, plate_id);
CREATE INDEX plate_claims_slot ON plate_claims (slot_id) WHERE released_at IS NULL;
CREATE INDEX plate_claims_submission ON plate_claims (submission_id) WHERE released_at IS NULL;
CREATE INDEX firing_receipts_recent ON firing_receipts (schedule_id, created_at DESC);
