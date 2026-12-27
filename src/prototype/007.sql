-- Separate a live installation from a fixture installation permanently.
CREATE TABLE pilot.live (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    installed_at timestamptz NOT NULL DEFAULT now(),
    history_before bigint,
    uid_validity bigint,
    imported_at timestamptz,
    mail_checked timestamptz,
    flags_checked timestamptz,
    calendar_checked timestamptz,
    calendar_requested timestamptz DEFAULT now(),
    worker_checked timestamptz,
    problems jsonb NOT NULL DEFAULT '{}'
);
CREATE TABLE pilot.contexts (
    name text PRIMARY KEY CHECK (name ~ '^[a-z][a-z0-9_-]{0,31}$'),
    update_at time,
    last_day date,
    requested_at timestamptz,
    processed_at timestamptz,
    processed_notes integer NOT NULL DEFAULT 0
);
INSERT INTO pilot.contexts(name) VALUES ('pilot'), ('studio'), ('personal'), ('bestellungen');
ALTER TABLE pilot.projects ADD FOREIGN KEY (context) REFERENCES pilot.contexts(name);
CREATE UNIQUE INDEX project_names ON pilot.projects(context,lower(name));
ALTER TABLE pilot.issues
    DROP CONSTRAINT issues_context_check,
    ADD FOREIGN KEY (context) REFERENCES pilot.contexts(name),
    ADD COLUMN project_manual boolean NOT NULL DEFAULT false,
    ADD COLUMN project_checked text,
    ADD COLUMN note_pending boolean NOT NULL DEFAULT false,
    ADD COLUMN note_changed timestamptz,
    ADD COLUMN manual_fields text[] NOT NULL DEFAULT '{}';
UPDATE pilot.issues SET project_manual=true WHERE project IS NOT NULL;
ALTER TABLE pilot.threads DROP CONSTRAINT threads_contexts_check,
    ADD CHECK (cardinality(contexts)>0);
ALTER TABLE pilot.messages DROP CONSTRAINT messages_contexts_check,
    ADD CHECK (cardinality(contexts)>0);
CREATE FUNCTION pilot.check_membership() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF cardinality(NEW.contexts) <> (SELECT count(*) FROM pilot.contexts WHERE name=ANY(NEW.contexts)) THEN
        RAISE EXCEPTION 'Invalid or duplicate message context';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER validate_membership BEFORE INSERT OR UPDATE OF contexts ON pilot.messages
FOR EACH ROW EXECUTE FUNCTION pilot.check_membership();
CREATE TRIGGER validate_route BEFORE INSERT OR UPDATE OF contexts ON pilot.threads
FOR EACH ROW EXECUTE FUNCTION pilot.check_membership();
CREATE INDEX context_mail ON pilot.messages USING gin(contexts);
CREATE INDEX recent_mail ON pilot.messages(sent_at DESC,id);
CREATE INDEX incoming_tasks ON pilot.instructions(issue_id) WHERE consumed_at IS NULL;

-- The capture precedes classification. No raw MIME or body is stored here.
-- local_key excludes Maildir flags. External Message-ID is only a lookup hint.
CREATE TABLE pilot.sources (
    local_key text PRIMARY KEY,
    message_id text NOT NULL UNIQUE,
    external_id text,
    fingerprint text NOT NULL,
    uid bigint,
    parents text[] NOT NULL,
    historical boolean NOT NULL,
    archive_only boolean NOT NULL,
    indexed_at timestamptz NOT NULL DEFAULT now(),
    headers jsonb NOT NULL,
    routed boolean NOT NULL DEFAULT false,
    suppressed boolean NOT NULL DEFAULT false,
    sender text,
    summarized boolean NOT NULL DEFAULT false,
    extracted boolean NOT NULL DEFAULT false,
    retry_at timestamptz NOT NULL DEFAULT now(),
    attempts integer NOT NULL DEFAULT 0,
    failure text
);
CREATE INDEX sender_rule ON pilot.sources(sender);
CREATE INDEX source_references ON pilot.sources(external_id);
CREATE INDEX source_uids ON pilot.sources(uid);
CREATE INDEX pending_mail ON pilot.sources(retry_at) WHERE NOT suppressed AND NOT summarized;
CREATE TABLE pilot.thread_summaries (
    thread_id uuid REFERENCES pilot.threads(id),
    context text REFERENCES pilot.contexts(name),
    digest text NOT NULL,
    summary text NOT NULL,
    PRIMARY KEY (thread_id,context)
);
CREATE TABLE pilot.flag_queue (
    message_id text PRIMARY KEY REFERENCES pilot.messages(id),
    revision bigint NOT NULL,
    seen boolean NOT NULL,
    attempts integer NOT NULL DEFAULT 0,
    retry_at timestamptz NOT NULL DEFAULT now(),
    failure text
);
CREATE TABLE pilot.register (
    kind text NOT NULL CHECK (kind IN ('order','return','document')),
    source_key text NOT NULL,
    order_key text NOT NULL,
    evidence jsonb NOT NULL,
    PRIMARY KEY(kind,source_key)
);
CREATE INDEX order_register ON pilot.register(order_key);
CREATE INDEX register_messages ON pilot.register((evidence->>'source'));
CREATE TABLE pilot.work_failures (
    kind text NOT NULL,
    identity text NOT NULL,
    digest text NOT NULL,
    retry_at timestamptz NOT NULL,
    PRIMARY KEY(kind,identity)
);
-- One monotonic change number for cheap refreshes over SSH. Rollbacks and
-- missed notifications cannot hide committed data from the next reader.
CREATE TABLE pilot.changes (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    generation bigint NOT NULL DEFAULT 0
);
INSERT INTO pilot.changes DEFAULT VALUES;
CREATE FUNCTION pilot.changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE pilot.changes SET generation=generation+1;
    RETURN NULL;
END;
$$;
DO $$
DECLARE tab text;
BEGIN
    FOREACH tab IN ARRAY ARRAY['messages','issues','projects','instructions','appointments',
        'calendars','order_links','order_evidence','order_reminder_receipts','register',
        'thread_summaries','contexts','flag_queue','task_windows'] LOOP
        EXECUTE format('CREATE TRIGGER changed AFTER INSERT OR UPDATE OR DELETE ON pilot.%I
                        FOR EACH STATEMENT EXECUTE FUNCTION pilot.changed()',tab);
    END LOOP;
END;
$$;
