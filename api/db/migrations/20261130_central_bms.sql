BEGIN;

CREATE SCHEMA IF NOT EXISTS central_bms;

CREATE TABLE IF NOT EXISTS central_bms.config (
    name text PRIMARY KEY,
    value text NOT NULL
);

CREATE TABLE IF NOT EXISTS central_bms.accounts (
    id uuid PRIMARY KEY,
    provider text NOT NULL CHECK (provider IN ('meta','infobip')),
    external_id text NOT NULL,
    name text NOT NULL,
    active boolean NOT NULL DEFAULT true,
    daily_limit integer CHECK (daily_limit > 0),
    archived_at timestamptz,
    UNIQUE (provider, external_id)
);

CREATE TABLE IF NOT EXISTS central_bms.senders (
    id uuid PRIMARY KEY,
    account_id uuid NOT NULL REFERENCES central_bms.accounts(id),
    provider text NOT NULL CHECK (provider IN ('meta','infobip')),
    external_id text NOT NULL,
    phone text NOT NULL,
    verified_name text,
    quality text,
    tier text,
    status text,
    active boolean NOT NULL DEFAULT true,
    hold_reason text,
    last_attempt_at timestamptz,
    UNIQUE (provider, external_id)
);

CREATE TABLE IF NOT EXISTS central_bms.templates (
    id uuid PRIMARY KEY,
    name text NOT NULL,
    language text NOT NULL,
    category text NOT NULL,
    components jsonb NOT NULL,
    variable_count integer NOT NULL,
    UNIQUE (name, language)
);

CREATE TABLE IF NOT EXISTS central_bms.approvals (
    template_id uuid NOT NULL REFERENCES central_bms.templates(id),
    account_id uuid NOT NULL REFERENCES central_bms.accounts(id),
    status text NOT NULL DEFAULT 'QUEUED',
    external_id text,
    reason text,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (template_id, account_id)
);

CREATE TABLE IF NOT EXISTS central_bms.campaigns (
    id uuid PRIMARY KEY,
    template_id uuid NOT NULL REFERENCES central_bms.templates(id),
    name text NOT NULL,
    variables jsonb NOT NULL,
    accounts uuid[] NOT NULL,
    pacing integer NOT NULL CHECK (pacing BETWEEN 1 AND 60),
    status text NOT NULL DEFAULT 'running',
    scheduled_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS central_bms.messages (
    id uuid PRIMARY KEY,
    campaign_id uuid NOT NULL REFERENCES central_bms.campaigns(id),
    phone text NOT NULL,
    variables jsonb NOT NULL,
    sender_id uuid REFERENCES central_bms.senders(id),
    status text NOT NULL DEFAULT 'queued',
    provider_id text,
    error text,
    attempted_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (campaign_id, phone)
);
CREATE INDEX IF NOT EXISTS central_messages_queue ON central_bms.messages(campaign_id, status);
CREATE INDEX IF NOT EXISTS central_messages_usage ON central_bms.messages(sender_id, attempted_at);
CREATE INDEX IF NOT EXISTS central_messages_provider ON central_bms.messages(provider_id) WHERE provider_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS central_bms.opt_out (
    phone text PRIMARY KEY,
    reason text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS central_bms.events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor_id uuid NOT NULL REFERENCES public.users(id),
    action text NOT NULL,
    object_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

COMMIT;
