-- ARGOS V2 | Enterprise authorization
-- Migration prepared only; execution requires a separate decision.

CREATE TABLE IF NOT EXISTS argos_v2_enterprise_authorizations (
    id UUID PRIMARY KEY,
    operation_id UUID NOT NULL UNIQUE
        REFERENCES argos_operations(id),
    cnpj VARCHAR(14) NOT NULL,
    authorized_by_user_id UUID NOT NULL
        REFERENCES users(id),
    evidence_reference TEXT NOT NULL,
    scope TEXT NOT NULL,
    authorized_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT argos_v2_auth_scope_nonempty
        CHECK (length(trim(scope)) > 0),
    CONSTRAINT argos_v2_auth_evidence_nonempty
        CHECK (length(trim(evidence_reference)) > 0)
);

CREATE INDEX IF NOT EXISTS
    idx_argos_v2_enterprise_authorizations_cnpj
ON argos_v2_enterprise_authorizations(cnpj);
