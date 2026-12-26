CREATE TABLE IF NOT EXISTS linear_deliveries (
    webhook uuid NOT NULL,
    delivery uuid NOT NULL,
    body_digest bytea NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (webhook, delivery),
    CHECK (webhook <> '00000000-0000-0000-0000-000000000000' AND delivery <> '00000000-0000-0000-0000-000000000000')
);

CREATE TABLE IF NOT EXISTS linear_bodies (
    webhook uuid NOT NULL,
    body_digest bytea NOT NULL,
    PRIMARY KEY (webhook, body_digest),
    CHECK (webhook <> '00000000-0000-0000-0000-000000000000')
);

CREATE TABLE IF NOT EXISTS linear_inbox (
    webhook uuid NOT NULL,
    team uuid NOT NULL,
    repository text NOT NULL,
    issue uuid NOT NULL,
    receipt uuid NOT NULL,
    queued_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (webhook, team, repository, issue),
    CHECK (webhook <> '00000000-0000-0000-0000-000000000000' AND team <> '00000000-0000-0000-0000-000000000000'
           AND issue <> '00000000-0000-0000-0000-000000000000' AND receipt <> '00000000-0000-0000-0000-000000000000')
);
