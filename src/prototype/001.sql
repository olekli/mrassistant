-- One isolated database, one pilot context and a single Todoist project.
-- Original mail stays in Maildir. An unreviewed message has no disposition.
CREATE TABLE pilot.issues (
    id uuid PRIMARY KEY,
    number bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    title text NOT NULL,
    summary text NOT NULL,
    category text NOT NULL CHECK (category IN ('needs-reply', 'needs-action')),
    priority smallint NOT NULL DEFAULT 4 CHECK (priority BETWEEN 1 AND 4),
    deadline date,
    scheduled text,
    completed boolean NOT NULL DEFAULT false,
    remote_id text UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE pilot.threads (
    id uuid PRIMARY KEY,
    issue_id uuid UNIQUE REFERENCES pilot.issues(id)
);

CREATE TABLE pilot.messages (
    id text PRIMARY KEY,
    fingerprint text NOT NULL,
    thread_id uuid NOT NULL REFERENCES pilot.threads(id),
    route text NOT NULL CHECK (route IN ('classified','thread')),
    headers jsonb NOT NULL,
    sent_at bigint NOT NULL,
    revision bigint NOT NULL DEFAULT 1,
    disposition text CHECK (disposition IN ('needs-reply','needs-action','acknowledge')),
    reviewed_at timestamptz,
    CHECK ((disposition IS NULL) = (reviewed_at IS NULL))
);
CREATE INDEX thread_history ON pilot.messages(thread_id, sent_at);

CREATE TABLE pilot.commands (
    id uuid PRIMARY KEY,
    digest text NOT NULL,
    result jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE pilot.instructions (
    id uuid PRIMARY KEY REFERENCES pilot.commands(id),
    issue_id uuid NOT NULL REFERENCES pilot.issues(id),
    note text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    consumed_at timestamptz
);

CREATE TABLE pilot.outbox (
    operation uuid PRIMARY KEY,
    issue_id uuid NOT NULL UNIQUE REFERENCES pilot.issues(id),
    -- Payload and binding are frozen before the first network attempt.
    payload jsonb,
    first_attempt timestamptz,
    attempts integer NOT NULL DEFAULT 0,
    next_attempt timestamptz NOT NULL DEFAULT now(),
    delivered_at timestamptz,
    held text,
    CHECK ((payload IS NULL) = (first_attempt IS NULL)),
    CHECK (delivered_at IS NULL OR held IS NULL)
);
CREATE TABLE pilot.provider (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    account_id text NOT NULL,
    project_id text NOT NULL,
    cursor text,
    last_sync timestamptz,
    problem text,
    retry_after timestamptz
);
CREATE TABLE pilot.updates (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    result jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
