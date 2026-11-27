ALTER TABLE users
    ADD COLUMN IF NOT EXISTS can_operate_argos_domains boolean NOT NULL DEFAULT false;
