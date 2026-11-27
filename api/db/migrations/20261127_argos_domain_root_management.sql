CREATE TABLE IF NOT EXISTS argos_domain_root_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    root_domain varchar(253) NOT NULL,
    action varchar(16) NOT NULL CHECK (action IN ('evidence', 'enable', 'disable')),
    evidence_reference text,
    zone_id varchar(64),
    actor_id uuid NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (action = 'disable' OR (evidence_reference IS NOT NULL AND zone_id IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_argos_domain_root_events_latest
    ON argos_domain_root_events (root_domain, id DESC);

ALTER TABLE argos_domain_publications
    ADD COLUMN IF NOT EXISTS root_zone_id varchar(64);
