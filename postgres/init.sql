-- Project Aletheia: Long-term audit archive for evicted conversation blocks
-- Raw transcripts are written here permanently when the Go gateway evicts
-- them from the hot Redis window. Nothing is ever deleted from this table.

CREATE TABLE IF NOT EXISTS sessions (
    session_id      TEXT PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_activity   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS archived_blocks (
    id              BIGSERIAL PRIMARY KEY,
    session_id      TEXT NOT NULL REFERENCES sessions(session_id),
    block_seq       BIGINT NOT NULL,        -- monotonic position within the session
    role            TEXT NOT NULL,            -- "user" | "assistant" | "system"
    raw_text        TEXT NOT NULL,
    byte_length     INTEGER NOT NULL,
    archived_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    compression_run_id UUID NOT NULL          -- groups blocks evicted in the same compression pass
);

CREATE INDEX IF NOT EXISTS idx_archived_blocks_session
    ON archived_blocks (session_id, block_seq);

CREATE INDEX IF NOT EXISTS idx_archived_blocks_run
    ON archived_blocks (compression_run_id);

-- Every compression pass produces exactly one summary payload that gets
-- prepended back into the Redis window. We keep a durable copy here too,
-- so the summary lineage is auditable even after Redis evicts it.
CREATE TABLE IF NOT EXISTS compression_runs (
    compression_run_id UUID PRIMARY KEY,
    session_id          TEXT NOT NULL REFERENCES sessions(session_id),
    triggered_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    blocks_evicted       INTEGER NOT NULL,
    raw_bytes_in         INTEGER NOT NULL,
    summary_bytes_out    INTEGER NOT NULL,
    compression_ratio    NUMERIC(5,4) NOT NULL, -- summary_bytes_out / raw_bytes_in
    summary_json         JSONB NOT NULL          -- entities + action_states + summary_text
);

CREATE INDEX IF NOT EXISTS idx_compression_runs_session
    ON compression_runs (session_id, triggered_at);
