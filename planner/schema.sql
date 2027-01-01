CREATE TABLE IF NOT EXISTS scopes (
    id text PRIMARY KEY,
    level text NOT NULL CHECK (level IN ('org','division','project','repo')),
    parent text REFERENCES scopes(id),
    repository text,
    CHECK ((level = 'org') = (parent IS NULL)),
    CHECK ((level = 'repo') = (repository IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS capabilities (
    name text PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('skill','tool','script'))
);

-- An organization image is for source intake. Developer images bind to one repo scope.
CREATE UNIQUE INDEX IF NOT EXISTS scopes_id_level_key ON scopes(id, level);
CREATE TABLE IF NOT EXISTS scope_images (
    scope text NOT NULL,
    level text NOT NULL CHECK (level IN ('org','repo')),
    version integer NOT NULL CHECK (version > 0),
    image text NOT NULL CHECK (image ~ '^(?:[a-z0-9][a-z0-9._:/-]*@)?sha256:[0-9a-f]{64}$'),
    active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, version),
    FOREIGN KEY (scope,level) REFERENCES scopes(id,level)
);
CREATE OR REPLACE VIEW active_scope_images AS
SELECT DISTINCT ON (scope) scope, level, version, image
FROM scope_images WHERE active ORDER BY scope, version DESC;

CREATE TABLE IF NOT EXISTS capability_versions (
    capability text NOT NULL REFERENCES capabilities(name),
    version integer NOT NULL CHECK (version > 0),
    active boolean NOT NULL DEFAULT true,
    artifact_path text,
    digest text,
    settings jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(settings) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (capability,version),
    CHECK ((artifact_path IS NULL) = (digest IS NULL)),
    CHECK (digest IS NULL OR digest ~ '^[a-f0-9]{64}$')
);
CREATE INDEX IF NOT EXISTS capability_versions_active
    ON capability_versions(capability, version DESC) WHERE active;

CREATE OR REPLACE VIEW active_capabilities AS
SELECT DISTINCT ON (capability) capability, version, artifact_path, digest, settings
FROM capability_versions WHERE active ORDER BY capability,version DESC;

CREATE TABLE IF NOT EXISTS agent_grants (
    scope text REFERENCES scopes(id),
    agent text NOT NULL,
    capability text REFERENCES capabilities(name),
    enabled boolean NOT NULL,
    PRIMARY KEY (scope,agent,capability)
);

-- A scope may select a specific active release without changing other repositories.
CREATE TABLE IF NOT EXISTS agent_releases (
    scope text NOT NULL,
    agent text NOT NULL,
    capability text NOT NULL,
    version integer NOT NULL,
    PRIMARY KEY (scope,agent,capability),
    FOREIGN KEY (scope,agent,capability) REFERENCES agent_grants(scope,agent,capability) ON DELETE CASCADE,
    FOREIGN KEY (capability,version) REFERENCES capability_versions(capability,version)
);

CREATE TABLE IF NOT EXISTS learnings (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    scope text NOT NULL REFERENCES scopes(id),
    agent text NOT NULL,
    topic text NOT NULL,
    lesson text NOT NULL,
    evidence text NOT NULL,
    approved_by text,
    expires_at timestamptz
);

CREATE TABLE IF NOT EXISTS planner_paths (
    scope text REFERENCES scopes(id),
    path text NOT NULL,
    PRIMARY KEY (scope,path)
);

CREATE TABLE IF NOT EXISTS planner_skills (
    scope text REFERENCES scopes(id),
    agent text NOT NULL,
    stage text NOT NULL CHECK (stage IN ('all','feature','ticket','bug','security','market_analysis','security_practices','architecture_choice')),
    capability text REFERENCES capabilities(name),
    PRIMARY KEY (scope,agent,stage,capability)
);
ALTER TABLE planner_skills DROP CONSTRAINT IF EXISTS planner_skills_stage_check;
ALTER TABLE planner_skills ADD CONSTRAINT planner_skills_stage_check
    CHECK (stage IN ('all','feature','ticket','bug','security','market_analysis','security_practices','architecture_choice','api','retry'));

CREATE TABLE IF NOT EXISTS planner_runs (
    id text PRIMARY KEY,
    scope text NOT NULL REFERENCES scopes(id),
    request_id text NOT NULL,
    revision integer NOT NULL,
    policy_hash text NOT NULL,
    route jsonb NOT NULL,
    mode text NOT NULL DEFAULT 'plan' CHECK (mode IN ('plan','be-delusional')),
    spec jsonb,
    spec_hash text,
    approved_by text,
    CHECK ((spec IS NULL) = (spec_hash IS NULL))
);

ALTER TABLE planner_runs ADD COLUMN IF NOT EXISTS paused boolean NOT NULL DEFAULT false;

-- Only admission opts new runs in. Existing checkpoints keep their wire contract.
ALTER TABLE planner_runs ADD COLUMN IF NOT EXISTS handoff_protocol smallint NOT NULL DEFAULT 0
    CHECK (handoff_protocol IN (0, 1));

-- A stretch proposal can accompany a normal plan for the same intake revision.
ALTER TABLE planner_runs ADD COLUMN IF NOT EXISTS mode text NOT NULL DEFAULT 'plan'
    CHECK (mode IN ('plan','be-delusional'));
CREATE UNIQUE INDEX IF NOT EXISTS planner_runs_policy_key
    ON planner_runs(scope,request_id,revision,mode,policy_hash);
DROP INDEX IF EXISTS planner_runs_mode_key;
ALTER TABLE planner_runs DROP CONSTRAINT IF EXISTS planner_runs_scope_request_id_revision_key;

-- Immutable host-filed obligations for an intake that has not been planned yet.
CREATE TABLE IF NOT EXISTS intake_requirements (
    scope text NOT NULL REFERENCES scopes(id),
    request_id text NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    intake_digest text NOT NULL,
    source text NOT NULL,
    id text NOT NULL UNIQUE,
    digest text NOT NULL,
    document jsonb NOT NULL,
    PRIMARY KEY (scope,request_id,revision)
);

-- A continuity decision records an explicit owner authorization for one new hash.
-- It is never an approval credential and cannot be spent a second time.
CREATE TABLE IF NOT EXISTS approval_continuity (
    source_run text PRIMARY KEY,
    target_run text UNIQUE NOT NULL REFERENCES planner_runs(id),
    owner text NOT NULL,
    decision jsonb NOT NULL,
    digest text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (source_run<>target_run)
);

CREATE TABLE IF NOT EXISTS planner_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id text NOT NULL REFERENCES planner_runs(id),
    capability text NOT NULL,
    outcome text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- A step is visible while running. Its terminal state is written once on exit.
-- Closed public graph artifact, never a Planner checkpoint or historical backfill.
ALTER TABLE planner_runs ADD COLUMN IF NOT EXISTS graphify_metadata jsonb;

CREATE TABLE IF NOT EXISTS planner_steps (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id text NOT NULL REFERENCES planner_runs(id),
    task_id text,
    step text NOT NULL,
    attempt integer NOT NULL CHECK (attempt > 0),
    exit_criteria text NOT NULL,
    status text NOT NULL DEFAULT 'running' CHECK (status IN
        ('running','passed','waiting','blocked','failed','skipped','stopped','scheduled')),
    reason text,
    details jsonb NOT NULL DEFAULT '{}'::jsonb,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    CHECK ((status = 'running') = (finished_at IS NULL))
);
CREATE INDEX IF NOT EXISTS planner_steps_run_order ON planner_steps(run_id,id);

-- A step's progress and its validated model reply share a single durable event stream.
CREATE TABLE IF NOT EXISTS agent_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id text NOT NULL REFERENCES planner_runs(id),
    step_id bigint NOT NULL REFERENCES planner_steps(id),
    phase text NOT NULL CHECK (phase IN ('started','finished')),
    agent text NOT NULL,
    task_id text,
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    digest text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (step_id, phase)
);
CREATE INDEX IF NOT EXISTS agent_events_run_order ON agent_events(run_id,id);

-- The run supplies repository, request and revision. Keep the episode small and
-- reference the original step instead of copying its details or model inputs.
CREATE TABLE IF NOT EXISTS agent_memory (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id text NOT NULL REFERENCES planner_runs(id),
    agent text NOT NULL CHECK (agent ~ '^[a-zA-Z0-9_-]{1,80}$'),
    task_id text NOT NULL DEFAULT '',
    event_key text NOT NULL CHECK (event_key ~ '^[a-zA-Z0-9_.:-]{1,128}$'),
    action text NOT NULL CHECK (action ~ '^[a-zA-Z0-9_.-]{1,80}$'),
    outcome text NOT NULL CHECK (outcome IN
        ('passed','waiting','blocked','failed','skipped','stopped','scheduled')),
    step_id bigint UNIQUE REFERENCES planner_steps(id),
    evidence_ref text CHECK (evidence_ref ~ '^[a-zA-Z0-9_.:-]{1,128}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (run_id,agent,task_id,event_key)
);
CREATE INDEX IF NOT EXISTS agent_memory_recall ON agent_memory(run_id,task_id,id DESC);
CREATE INDEX IF NOT EXISTS planner_runs_recall ON planner_runs(scope,request_id,revision DESC);

-- Only a verified wave advances the build. Edits are private to this run.
CREATE TABLE IF NOT EXISTS build_waves (
    run_id text NOT NULL REFERENCES planner_runs(id),
    wave integer NOT NULL CHECK (wave > 0),
    edits jsonb NOT NULL CHECK (jsonb_typeof(edits) = 'object'),
    digest text NOT NULL,
    receipts jsonb NOT NULL CHECK (jsonb_typeof(receipts) = 'array'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (run_id,wave)
);

-- A verified task survives a crash before its entire wave is integrated.
CREATE TABLE IF NOT EXISTS build_checkpoints (
    run_id text NOT NULL REFERENCES planner_runs(id),
    task_id text NOT NULL,
    payload jsonb NOT NULL,
    digest text NOT NULL,
    PRIMARY KEY (run_id,task_id)
);

CREATE TABLE IF NOT EXISTS hawkeye_verdicts (
    run_id text PRIMARY KEY REFERENCES planner_runs(id),
    external_run text NOT NULL UNIQUE,
    receipt jsonb NOT NULL,
    digest text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- One delivery per approved run. External writes are preceded by a durable intent.
CREATE TABLE IF NOT EXISTS delivery_runs (
    run_id text PRIMARY KEY REFERENCES planner_runs(id),
    repository text NOT NULL,
    actor text NOT NULL,
    branch text NOT NULL,
    base_branch text NOT NULL,
    candidate text NOT NULL,
    head text,
    pr_number integer CHECK (pr_number > 0),
    status text NOT NULL CHECK (status IN ('prepared','branch_pending','pr_pending',
        'awaiting_review','changes_requested','approved','blocked','closed','merged')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    last_poll timestamptz,
    closed_at timestamptz,
    UNIQUE(repository,branch),
    UNIQUE(repository,pr_number)
);

CREATE TABLE IF NOT EXISTS run_log (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id text NOT NULL REFERENCES planner_runs(id),
    event_key text NOT NULL,
    event text NOT NULL,
    details jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(run_id,event_key)
);
CREATE INDEX IF NOT EXISTS run_log_order ON run_log(run_id,id);

-- Feedback remains separate from the immutable approved story and from executable instructions.
CREATE TABLE IF NOT EXISTS delivery_feedback (
    run_id text NOT NULL REFERENCES delivery_runs(run_id),
    event_key text NOT NULL,
    source text NOT NULL,
    author text NOT NULL,
    reference text NOT NULL,
    body_hash text NOT NULL,
    action text NOT NULL CHECK (action IN ('review','recheck','change','ignored')),
    status text NOT NULL CHECK (status IN ('pending','done','blocked')),
    PRIMARY KEY (run_id,event_key)
);

CREATE TABLE IF NOT EXISTS delivery_followups (
    run_id text NOT NULL,
    event_key text NOT NULL,
    requirement text NOT NULL CHECK (length(requirement) BETWEEN 1 AND 3000),
    job_id integer,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (run_id,event_key),
    FOREIGN KEY (run_id,event_key) REFERENCES delivery_feedback(run_id,event_key)
);

-- Opt-in local operator events. No run is enrolled by the schema installation.
CREATE TABLE IF NOT EXISTS local_operator_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id text NOT NULL REFERENCES planner_runs(id),
    mode text NOT NULL CHECK (mode IN ('plan','build')),
    binding text NOT NULL,
    episode bigint NOT NULL CHECK (episode >= 0),
    phase text NOT NULL CHECK (phase IN ('running','requested','paused','resume_requested','finished','unavailable')),
    checkpoint text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(run_id,mode,episode,phase)
);
