-- Firing-slot scheduling downstream of an approved firing-strength run.
--
-- 送检会压碎陶板，所以一块陶板在一个窑次里同一时刻只能落到一处：
--   * 已占未开烧位（slot）占着计划开烧的原板；
--   * 送检单（submission）占着被压碎的板；
--   * 替补（substitute）占着一块未排板，可调配给一个排程位，但不可共用。
-- plate_claims 用一张台账表达这三类占用：一块板在一个窑次里至多一条活占用（部分唯一
-- 索引见 004），替补另受「每个排程位至多一块在役替补」约束。已开烧的板仍保留活占用，
-- 因此永远不会被再次排入或送检。

CREATE TABLE firing_schedules (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    name text NOT NULL,
    minimum_mpa double precision NOT NULL CHECK (minimum_mpa BETWEEN 20 AND 70),
    created_by uuid NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, name)
);

-- 已占未开烧位。plate_id 是计划开烧的原板（建位时冻结的预测区间见 predicted_*）；
-- fired_plate_id 是真正开烧的那块（跌线换板后可能是替补）。开烧时把当时的预测区间
-- 冻结进 fired_*，之后回读不重算。
CREATE TABLE firing_slots (
    id uuid PRIMARY KEY,
    schedule_id uuid NOT NULL REFERENCES firing_schedules(id),
    position integer NOT NULL CHECK (position > 0),
    plate_id text NOT NULL,
    status text NOT NULL DEFAULT 'occupied' CHECK (status IN ('occupied','fired')),
    predicted_bending_mpa double precision NOT NULL,
    predictive_lower_mpa double precision NOT NULL,
    predictive_upper_mpa double precision NOT NULL,
    fired_plate_id text,
    origin text CHECK (origin IN ('planned','substituted')),
    fired_mean_mpa double precision,
    fired_lower_mpa double precision,
    fired_upper_mpa double precision,
    fired_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (schedule_id, position),
    CHECK ((status='fired') = (fired_at IS NOT NULL)),
    CHECK ((status='fired') = (origin IS NOT NULL)),
    CHECK ((status='fired') = (fired_plate_id IS NOT NULL)),
    CHECK ((status='fired') = (fired_mean_mpa IS NOT NULL))
);

-- 送检单。送检压碎一块窄区间不透光的板；同 schedule 内同一 request_key 重试不重复送检。
CREATE TABLE firing_submissions (
    id uuid PRIMARY KEY,
    schedule_id uuid NOT NULL REFERENCES firing_schedules(id),
    request_key text NOT NULL,
    plate_id text NOT NULL,
    status text NOT NULL DEFAULT 'submitted' CHECK (status IN ('submitted','measured')),
    expected_width_reduction double precision NOT NULL,
    measured_bending_mpa double precision,
    confirmed_at timestamptz NOT NULL DEFAULT now(),
    measured_at timestamptz,
    created_by uuid NOT NULL REFERENCES users(id),
    UNIQUE (schedule_id, request_key),
    CHECK ((status='measured') = (measured_bending_mpa IS NOT NULL)),
    CHECK ((status='measured') = (measured_at IS NOT NULL))
);

-- 陶板占用台账：一块板在一个窑次（run）里至多一条活占用，多个排程共享同一窑次的
-- 板池也不会重复占用。schedule_id 记录占用出自哪个排程。
CREATE TABLE plate_claims (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    schedule_id uuid NOT NULL REFERENCES firing_schedules(id),
    plate_id text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('slot','submission','substitute')),
    slot_id uuid REFERENCES firing_slots(id),
    submission_id uuid REFERENCES firing_submissions(id),
    released_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((kind='submission') = (submission_id IS NOT NULL)),
    CHECK ((kind IN ('slot','substitute')) = (slot_id IS NOT NULL))
);

-- 开烧回执：把一次「决定并开烧」的结果冻结下来，供下游按原判定回读。
CREATE TABLE firing_receipts (
    id uuid PRIMARY KEY,
    schedule_id uuid NOT NULL REFERENCES firing_schedules(id),
    request_key text,
    dataset_sha256 char(64) NOT NULL,
    fired_planned jsonb NOT NULL CHECK (jsonb_typeof(fired_planned) = 'array'),
    fired_substituted jsonb NOT NULL CHECK (jsonb_typeof(fired_substituted) = 'array'),
    held jsonb NOT NULL CHECK (jsonb_typeof(held) = 'array'),
    snapshot jsonb NOT NULL CHECK (jsonb_typeof(snapshot) = 'object'),
    created_by uuid NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (schedule_id, request_key)
);
