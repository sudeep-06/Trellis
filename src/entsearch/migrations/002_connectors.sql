-- Phase 3C: connector installations, encrypted OAuth credentials and webhook deduplication.

CREATE TABLE IF NOT EXISTS connector_installations (
    installation_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL CHECK (provider IN ('slack', 'github', 'confluence', 'gdrive')),
    tenant_id TEXT NOT NULL DEFAULT 'default',
    encrypted_credentials TEXT NOT NULL,
    encrypted_webhook_secret TEXT,
    cursor TEXT,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'error')),
    last_error TEXT,
    last_sync_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS connector_installations_provider
    ON connector_installations (provider, status);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    delivery_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    installation_id TEXT,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
