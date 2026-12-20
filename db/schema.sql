CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS appointments (
    id BIGSERIAL PRIMARY KEY,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    booking_id TEXT NOT NULL,
    appt_date DATE NOT NULL,
    appt_time TEXT NOT NULL,
    service TEXT NOT NULL,
    patient_name TEXT NOT NULL,
    patient_phone TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'confirmed',
    sync_status TEXT NOT NULL DEFAULT 'synced',
    google_event_id TEXT,
    sync_attempts INT NOT NULL DEFAULT 0,
    last_sync_error TEXT,
    synced_at TIMESTAMPTZ,
    reminder_claimed_at TIMESTAMPTZ,
    reminder_sent_at TIMESTAMPTZ,
    reminder_attempts INT NOT NULL DEFAULT 0,
    duration_minutes INT NOT NULL DEFAULT 60,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_id, booking_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_appointments_active_slot
    ON appointments (tenant_id, appt_date, appt_time)
    WHERE status = 'confirmed';

CREATE TABLE IF NOT EXISTS kb_chunks (
    id BIGSERIAL PRIMARY KEY,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    chunk_id TEXT NOT NULL,
    source TEXT NOT NULL,
    section TEXT NOT NULL,
    content TEXT NOT NULL,
    raw_content TEXT NOT NULL,
    embedding vector(1536) NOT NULL,
    tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED,
    UNIQUE (tenant_id, chunk_id)
);

CREATE INDEX IF NOT EXISTS idx_kb_chunks_tenant_tsv
    ON kb_chunks USING GIN (tsv);

CREATE INDEX IF NOT EXISTS idx_kb_chunks_tenant_embedding
    ON kb_chunks USING hnsw (embedding vector_cosine_ops);

CREATE TABLE IF NOT EXISTS semantic_cache (
    id BIGSERIAL PRIMARY KEY,
    tenant_id TEXT NOT NULL DEFAULT 'default',
    kb_version TEXT NOT NULL DEFAULT 'v1',
    query_text TEXT NOT NULL,
    embedding vector(1536) NOT NULL,
    reply TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_semantic_cache_tenant_version
    ON semantic_cache (tenant_id, kb_version, expires_at);

CREATE INDEX IF NOT EXISTS idx_semantic_cache_embedding
    ON semantic_cache USING hnsw (embedding vector_cosine_ops);
