BEGIN;

SELECT pg_advisory_xact_lock(82422401);

CREATE TABLE IF NOT EXISTS projects (
    id text PRIMARY KEY CHECK (id ~ '^[a-z][a-z0-9-]{0,62}$'),
    name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 100),
    daily_run_limit integer NOT NULL DEFAULT 200 CHECK (daily_run_limit BETWEEN 1 AND 100000),
    enabled boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS agent_definitions (
    id text PRIMARY KEY CHECK (id ~ '^[a-z][a-z0-9-]{0,62}$'),
    name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 100),
    profile jsonb NOT NULL CHECK (jsonb_typeof(profile) = 'object'),
    enabled boolean NOT NULL DEFAULT true,
    revision integer NOT NULL DEFAULT 1,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS project_agents (
    project_id text REFERENCES projects (id),
    agent_id text REFERENCES agent_definitions (id),
    PRIMARY KEY (project_id, agent_id)
);

CREATE TABLE IF NOT EXISTS project_keys (
    id uuid PRIMARY KEY,
    project_id text NOT NULL REFERENCES projects (id),
    name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 100),
    secret_hash bytea NOT NULL UNIQUE,
    prefix text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);

CREATE TABLE IF NOT EXISTS admin_sessions (
    secret_hash bytea PRIMARY KEY,
    owner_hash bytea NOT NULL,
    expires_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS admin_audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    action text NOT NULL,
    target text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS agent_runs (
    id uuid PRIMARY KEY,
    request_key text,
    project_id text REFERENCES projects (id),
    agent_revision integer,
    agent_profile jsonb,
    agent text NOT NULL,
    input text NOT NULL,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'completed', 'failed')),
    result text,
    usage jsonb,
    error text,
    lease_until timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    CHECK ((status = 'running') = (lease_until IS NOT NULL)),
    CHECK ((status IN ('completed', 'failed')) = (finished_at IS NOT NULL))
);

ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS project_id text REFERENCES projects (id);
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS agent_revision integer;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS usage jsonb;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS agent_profile jsonb;
ALTER TABLE agent_runs DROP CONSTRAINT IF EXISTS agent_runs_request_key_key;
CREATE UNIQUE INDEX IF NOT EXISTS agent_runs_project_request_idx ON agent_runs (project_id, request_key);
CREATE INDEX IF NOT EXISTS agent_runs_project_time_idx ON agent_runs (project_id, created_at);

CREATE INDEX IF NOT EXISTS agent_runs_queue_idx ON agent_runs (created_at, id)
    WHERE status = 'queued';
CREATE INDEX IF NOT EXISTS agent_runs_lease_idx ON agent_runs (lease_until)
    WHERE status = 'running';

CREATE TABLE IF NOT EXISTS agent_run_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES agent_runs (id) ON DELETE CASCADE,
    kind text NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS agent_run_events_run_idx ON agent_run_events (run_id, id);

CREATE TABLE IF NOT EXISTS catalog_findings (
    id uuid PRIMARY KEY,
    project_id text NOT NULL REFERENCES projects (id),
    run_id uuid NOT NULL REFERENCES agent_runs (id),
    product_key text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('new', 'update')),
    published_on date NOT NULL,
    payload jsonb NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'publishing', 'published', 'ignored')),
    created_at timestamptz NOT NULL DEFAULT now(),
    reviewed_at timestamptz,
    publication jsonb,
    UNIQUE (project_id, product_key, kind, published_on)
);
ALTER TABLE catalog_findings ADD COLUMN IF NOT EXISTS publication jsonb;
ALTER TABLE catalog_findings DROP CONSTRAINT IF EXISTS catalog_findings_status_check;
ALTER TABLE catalog_findings ADD CONSTRAINT catalog_findings_status_check
    CHECK (status IN ('pending', 'publishing', 'published', 'ignored'));

CREATE INDEX IF NOT EXISTS catalog_findings_inbox_idx
    ON catalog_findings (project_id, status, created_at DESC);

COMMIT;
