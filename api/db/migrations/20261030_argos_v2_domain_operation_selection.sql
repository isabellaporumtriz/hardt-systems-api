-- ARGOS V2: selecao explicita do motor de dominio.
-- Nao concede autorizacao empresarial ou financeira.
-- Nao modifica o fluxo legado existente.

CREATE TABLE IF NOT EXISTS argos_v2_domain_operation_selection (
    id UUID PRIMARY KEY,
    operation_id UUID NOT NULL
        REFERENCES argos_operations(id),
    mode VARCHAR(20) NOT NULL
        CHECK (mode IN ('V2', 'DISABLED')),
    selected_by_user_id UUID NOT NULL
        REFERENCES users(id),
    evidence_reference TEXT NOT NULL
        CHECK (length(trim(evidence_reference)) > 0),
    selected_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    disabled_at TIMESTAMP NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT uq_argos_v2_domain_selection_operation
        UNIQUE (operation_id),

    CONSTRAINT ck_argos_v2_domain_selection_state
        CHECK (
            (mode = 'V2' AND disabled_at IS NULL)
            OR
            (mode = 'DISABLED' AND disabled_at IS NOT NULL)
        )
);

CREATE INDEX IF NOT EXISTS
    ix_argos_v2_domain_selection_mode
ON argos_v2_domain_operation_selection (mode);
