CREATE TABLE IF NOT EXISTS revision_search_fields (
    revision uuid NOT NULL REFERENCES revisions(id),
    position integer NOT NULL,
    field text NOT NULL CHECK (field IN ('body', 'contexts', 'decision_key')),
    content text NOT NULL,
    terms text[] NOT NULL,
    PRIMARY KEY (revision, position)
);

CREATE INDEX IF NOT EXISTS revision_search_terms ON revision_search_fields USING gin (terms);
CREATE INDEX IF NOT EXISTS revision_search_content ON revision_search_fields USING gin (content gin_trgm_ops);
