CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS branches (
    id uuid PRIMARY KEY,
    branch_key text UNIQUE NOT NULL,
    label text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    abandoned_at timestamptz,
    reason text,
    reason_source text,
    predecessor uuid REFERENCES branches(id)
);

CREATE TABLE IF NOT EXISTS evidence (
    id text PRIMARY KEY,
    source text NOT NULL,
    locator text NOT NULL,
    kind text NOT NULL,
    media_type text NOT NULL,
    event_at timestamptz,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    metadata jsonb NOT NULL,
    digest text NOT NULL,
    size bigint NOT NULL,
    UNIQUE (source, locator)
);

CREATE TABLE IF NOT EXISTS receipts (
    id uuid PRIMARY KEY,
    branch uuid NOT NULL REFERENCES branches(id),
    agent text NOT NULL,
    session_id text NOT NULL,
    turn_id text NOT NULL,
    fingerprint text NOT NULL,
    result jsonb NOT NULL,
    UNIQUE (branch, agent, session_id, turn_id)
);

CREATE TABLE IF NOT EXISTS memories (
    id uuid PRIMARY KEY,
    scope text NOT NULL,
    decision_key text,
    UNIQUE (scope, decision_key)
);

CREATE TABLE IF NOT EXISTS revisions (
    id uuid PRIMARY KEY,
    memory_id uuid NOT NULL REFERENCES memories(id),
    branch uuid NOT NULL REFERENCES branches(id),
    previous uuid REFERENCES revisions(id),
    receipt uuid REFERENCES receipts(id),
    body text NOT NULL,
    kind text NOT NULL,
    status text NOT NULL CHECK (status IN ('active', 'draft', 'working', 'historical', 'retracted')),
    contexts text[] NOT NULL,
    evidence_ids text[] NOT NULL CHECK (cardinality(evidence_ids) > 0),
    reason text,
    effective_at timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    published_at timestamptz,
    search_terms tsvector GENERATED ALWAYS AS (to_tsvector('simple', body)) STORED
);

CREATE INDEX IF NOT EXISTS revisions_memory ON revisions (memory_id, effective_at DESC, recorded_at DESC);
CREATE INDEX IF NOT EXISTS revisions_branch ON revisions (branch, recorded_at DESC);
CREATE INDEX IF NOT EXISTS revisions_contexts ON revisions USING gin (contexts);
CREATE INDEX IF NOT EXISTS revisions_search ON revisions USING gin (search_terms);
CREATE INDEX IF NOT EXISTS revisions_trigrams ON revisions USING gin (body gin_trgm_ops);
CREATE INDEX IF NOT EXISTS revisions_recent ON revisions (recorded_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS receipts_turn ON receipts (agent, session_id, turn_id);
ALTER TABLE branches DROP CONSTRAINT IF EXISTS branches_reason_source_fkey;
ALTER TABLE branches ADD CONSTRAINT branches_reason_source_fkey FOREIGN KEY (reason_source) REFERENCES evidence(id);
