-- The disposable trial owns one local collection per name. The contexts
-- array shares a collection without copying its occurrences or capacity.
CREATE TABLE pilot.calendars (
    name text PRIMARY KEY,
    contexts text[] NOT NULL,
    writable boolean NOT NULL,
    stale boolean NOT NULL DEFAULT false,
    last_success timestamptz NOT NULL DEFAULT now(),
    sample_origin date
);
INSERT INTO pilot.calendars (name,contexts,writable) VALUES
    ('Work','{pilot}',true),
    ('Studio','{studio}',true),
    ('Household','{personal}',true),
    ('Orders','{bestellungen}',true);

-- One independent choice per task at any nesting depth. Editing this
-- choice has no effect on existing reservations or provider-bound fields.
CREATE TABLE pilot.task_windows (
    issue_id uuid PRIMARY KEY REFERENCES pilot.issues(id) ON DELETE CASCADE,
    settings jsonb NOT NULL CHECK (jsonb_typeof(settings)='object')
);

-- Local wall-clock times in the trial's configured display timezone.
-- Only explicitly confirmed blocks have task links. Each occurrence has
-- its own key and revision, including when a task has several blocks.
CREATE TABLE pilot.appointments (
    id text PRIMARY KEY,
    calendar text NOT NULL REFERENCES pilot.calendars(name),
    title text NOT NULL,
    starts timestamp NOT NULL,
    ends timestamp NOT NULL CHECK (ends > starts),
    location text NOT NULL DEFAULT '',
    kind text NOT NULL CHECK (kind IN ('busy','free','window','blocked','block')),
    issue_id uuid REFERENCES pilot.issues(id),
    travel bigint NOT NULL DEFAULT 0 CHECK (travel BETWEEN 0 AND 1440),
    all_day boolean NOT NULL DEFAULT false,
    recurring boolean NOT NULL DEFAULT false,
    revision bigint NOT NULL DEFAULT 1,
    CHECK ((kind='block') = (issue_id IS NOT NULL))
);
CREATE INDEX task_reservations ON pilot.appointments(issue_id) WHERE issue_id IS NOT NULL;
