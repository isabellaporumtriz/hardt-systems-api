BEGIN;

CREATE TABLE IF NOT EXISTS argos_fleet_audits (
    id uuid PRIMARY KEY,
    started_at timestamptz NOT NULL DEFAULT now(),
    inventory_at timestamptz,
    last_consulted_at timestamptz
);

CREATE TABLE IF NOT EXISTS argos_fleet_profiles (
    audit_id uuid NOT NULL REFERENCES argos_fleet_audits(id) ON DELETE CASCADE,
    profile_id varchar(128) NOT NULL,
    observation jsonb,
    PRIMARY KEY (audit_id, profile_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS argos_fleet_one_open_audit
    ON argos_fleet_audits ((true)) WHERE inventory_at IS NULL;

ALTER TABLE argos_fleet_profiles
    ADD COLUMN IF NOT EXISTS profile_metadata jsonb NOT NULL DEFAULT '{}';

ALTER TABLE argos_fleet_audits
    ADD COLUMN IF NOT EXISTS completed_at timestamptz;

CREATE TABLE IF NOT EXISTS argos_fleet_worker_heartbeat (
    singleton boolean PRIMARY KEY CHECK (singleton),
    seen_at timestamptz NOT NULL
);

UPDATE argos_fleet_audits a SET completed_at = COALESCE(last_consulted_at, inventory_at)
WHERE completed_at IS NULL AND inventory_at IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM argos_fleet_profiles p WHERE p.audit_id = a.id AND p.observation IS NULL);

ALTER TABLE argos_fleet_profiles
    ADD COLUMN IF NOT EXISTS registry_snapshot jsonb;

CREATE TABLE IF NOT EXISTS argos_fleet_meta_evidence (
    id uuid PRIMARY KEY,
    profile_id varchar(128) NOT NULL,
    business_id varchar(40) NOT NULL,
    observed_at timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    reviewed_by uuid NOT NULL REFERENCES users(id),
    payload jsonb NOT NULL
);

CREATE INDEX IF NOT EXISTS argos_fleet_meta_evidence_lookup
    ON argos_fleet_meta_evidence (profile_id, business_id, observed_at DESC, recorded_at DESC);

COMMIT;
