BEGIN;

CREATE TABLE IF NOT EXISTS central_bms.argos_share_checkpoints (
    waba_id text NOT NULL,
    business_id text NOT NULL,
    partner_id text NOT NULL,
    authority_reference text NOT NULL,
    state text NOT NULL CHECK (state IN ('AWAITING_OWNER_GRANT','SHARED','BLOCKED')),
    reason text,
    actor_id uuid NOT NULL REFERENCES public.users(id),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (waba_id, business_id, partner_id)
);

COMMIT;
