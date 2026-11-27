CREATE TABLE IF NOT EXISTS argos_domain_publications (
    id UUID PRIMARY KEY,
    operation_id UUID NOT NULL REFERENCES argos_operations(id),
    root_domain VARCHAR(253) NOT NULL,
    hostname VARCHAR(253) NOT NULL UNIQUE,
    request_hash VARCHAR(64) NOT NULL,
    html TEXT NOT NULL,
    meta_content VARCHAR(256),
    status VARCHAR(24) NOT NULL DEFAULT 'reserved'
        CHECK (status IN ('reserved', 'pending_https', 'published')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    published_at TIMESTAMPTZ,
    last_checked_at TIMESTAMPTZ,
    meta_valid BOOLEAN,
    CHECK (hostname LIKE '%.' || root_domain)
);

CREATE INDEX IF NOT EXISTS idx_argos_domain_publications_root
    ON argos_domain_publications (root_domain);
