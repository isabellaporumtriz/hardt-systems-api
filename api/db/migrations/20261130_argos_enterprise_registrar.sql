BEGIN;

ALTER TABLE public.users
    ADD COLUMN IF NOT EXISTS can_register_argos_enterprise_authorizations boolean NOT NULL DEFAULT false;

COMMIT;
