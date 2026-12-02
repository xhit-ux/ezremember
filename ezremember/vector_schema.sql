CREATE TABLE IF NOT EXISTS embeddings (
    revision uuid PRIMARY KEY REFERENCES revisions(id),
    model text NOT NULL,
    values vector NOT NULL
);

CREATE TABLE IF NOT EXISTS embedding_indexes (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    state text NOT NULL CHECK (state IN ('active', 'building', 'retired')),
    specification jsonb NOT NULL,
    backfill_after uuid,
    backfilled boolean NOT NULL DEFAULT false,
    error text
);
CREATE UNIQUE INDEX IF NOT EXISTS embedding_index_state
    ON embedding_indexes (state) WHERE state IN ('active', 'building');

CREATE TABLE IF NOT EXISTS embedding_jobs (
    index_id bigint NOT NULL REFERENCES embedding_indexes(id) ON DELETE CASCADE,
    revision uuid NOT NULL REFERENCES revisions(id),
    complete boolean NOT NULL DEFAULT false,
    attempts integer NOT NULL DEFAULT 0,
    retry_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    error text,
    PRIMARY KEY (index_id, revision)
);
CREATE INDEX IF NOT EXISTS embedding_jobs_pending
    ON embedding_jobs (index_id, retry_at, revision) WHERE NOT complete;

CREATE TABLE IF NOT EXISTS embedding_chunks (
    index_id bigint NOT NULL,
    revision uuid NOT NULL,
    position integer NOT NULL,
    start_offset integer NOT NULL,
    end_offset integer NOT NULL CHECK (end_offset > start_offset),
    values vector(512) NOT NULL,
    PRIMARY KEY (index_id, revision, position),
    FOREIGN KEY (index_id, revision) REFERENCES embedding_jobs(index_id, revision) ON DELETE CASCADE
);

CREATE OR REPLACE FUNCTION enqueue_revision_embedding() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO embedding_jobs (index_id, revision)
    SELECT id, NEW.id FROM embedding_indexes WHERE state IN ('active', 'building')
    ON CONFLICT DO NOTHING;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE TRIGGER revisions_embedding AFTER INSERT ON revisions
FOR EACH ROW EXECUTE FUNCTION enqueue_revision_embedding();
