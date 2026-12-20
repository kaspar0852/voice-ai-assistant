CREATE TABLE IF NOT EXISTS tenants (
    tenant_id TEXT PRIMARY KEY,
    clinic_name TEXT NOT NULL,
    timezone TEXT NOT NULL DEFAULT 'America/New_York',
    palette TEXT NOT NULL DEFAULT 'ocean',
    voice_id TEXT NOT NULL DEFAULT 'alloy',
    logo_path TEXT,
    schedule_config JSONB,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_tenants_active_created
    ON tenants (is_active, created_at DESC);
