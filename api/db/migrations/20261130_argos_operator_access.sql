BEGIN;

CREATE TABLE IF NOT EXISTS argos_operator_actions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor_id uuid NOT NULL REFERENCES users(id),
    action text NOT NULL,
    object_id uuid NOT NULL,
    occurred_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS argos_operator_actions_object
    ON argos_operator_actions (action, object_id);

COMMIT;
