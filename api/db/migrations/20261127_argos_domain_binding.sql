ALTER TABLE argos_domain_publications
    ADD COLUMN IF NOT EXISTS binding_stage text,
    ADD COLUMN IF NOT EXISTS binding_message text,
    ADD COLUMN IF NOT EXISTS binding_certificate_observed boolean;
