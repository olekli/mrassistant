-- The live mirror is opt-in. The old, single-project fixture tables and
-- receipts are deliberately not imported. Never bind a remote item by name.
ALTER TABLE pilot.projects ADD COLUMN id uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE;
ALTER TABLE pilot.issues DROP CONSTRAINT issues_context_project_fkey,
    ADD FOREIGN KEY (context,project) REFERENCES pilot.projects(context,name) ON UPDATE CASCADE,
    ADD COLUMN field_versions jsonb NOT NULL DEFAULT '{}',
    -- An explicit instruction supersedes earlier instructions. Direct edits
    -- from the reader or Todoist remain protected from all model updates.
    ADD COLUMN instruction_fields text[] NOT NULL DEFAULT '{}';
CREATE INDEX task_children ON pilot.issues(parent_id) WHERE parent_id IS NOT NULL;

-- The existing task_revised trigger runs first. Track a field even if the
-- user changes it back while an earlier operation is still in flight.
CREATE FUNCTION pilot.task_versions() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE field text;
BEGIN
    FOREACH field IN ARRAY ARRAY['title','priority','deadline','scheduled','completed','parent_id','project'] LOOP
        IF to_jsonb(OLD)->field IS DISTINCT FROM to_jsonb(NEW)->field
           OR (field=ANY(NEW.manual_fields) AND NOT field=ANY(OLD.manual_fields))
           OR (field=ANY(NEW.instruction_fields) AND NOT field=ANY(OLD.instruction_fields)) THEN
            NEW.field_versions := NEW.field_versions || jsonb_build_object(field,NEW.revision);
        END IF;
    END LOOP;
    RETURN NEW;
END;
$$;
CREATE TRIGGER task_versions BEFORE UPDATE ON pilot.issues FOR EACH ROW
    EXECUTE FUNCTION pilot.task_versions();

-- Writers serialize structural operations before acquiring issue locks.
-- Check the final tree, so a whole branch can be changed in one transaction.
CREATE FUNCTION pilot.check_task_branch() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM pilot.issues child JOIN pilot.issues p ON p.id=child.parent_id
        WHERE (p.id=NEW.id OR child.id=NEW.id) AND
              (p.context<>child.context OR p.merged_into IS NOT NULL
               OR (p.completed AND NOT child.completed))) THEN
        RAISE EXCEPTION 'Invalid task hierarchy';
    END IF;
    RETURN NULL;
END;
$$;
CREATE CONSTRAINT TRIGGER task_branch AFTER INSERT OR UPDATE OF parent_id,completed,merged_into,context
    ON pilot.issues DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION pilot.check_task_branch();

-- No API key, raw provider response, mail, instruction or checklist text
-- belongs in these tables. Only the isolated HTTP adapter holds the key.
CREATE TABLE pilot.todoist_account (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    account text,
    enabled boolean NOT NULL DEFAULT false,
    descriptions boolean NOT NULL DEFAULT false,
    activated timestamptz,
    preview text,
    preview_at timestamptz,
    cursor text,
    inventory jsonb NOT NULL DEFAULT '{}',
    last_pull timestamptz,
    last_push timestamptz,
    next_poll timestamptz NOT NULL DEFAULT now(),
    retry_after timestamptz,
    problem text,
    idle integer NOT NULL DEFAULT 0,
    failures integer NOT NULL DEFAULT 0,
    pulls bigint NOT NULL DEFAULT 0,
    full_pulls bigint NOT NULL DEFAULT 0,
    pushes bigint NOT NULL DEFAULT 0,
    attempts timestamptz[] NOT NULL DEFAULT '{}',
    baselines timestamptz[] NOT NULL DEFAULT '{}',
    CHECK (NOT enabled OR (account IS NOT NULL AND activated IS NOT NULL))
);
INSERT INTO pilot.todoist_account DEFAULT VALUES;

-- local_id is the context name, project UUID or issue UUID. One remote
-- object cannot be bound twice, even if an account has duplicate titles.
CREATE TABLE pilot.todoist_links (
    kind text CHECK (kind IN ('project','section','item')),
    local_id text,
    context text NOT NULL REFERENCES pilot.contexts(name),
    remote_id text,
    common jsonb NOT NULL DEFAULT '{}',
    work_seen text[] NOT NULL DEFAULT '{}',
    checked_version bigint,
    pending_since timestamptz,
    problem text,
    PRIMARY KEY (kind,local_id),
    UNIQUE (kind,remote_id)
);
CREATE TABLE pilot.todoist_writes (
    id uuid PRIMARY KEY,
    kind text NOT NULL,
    local_id text NOT NULL,
    command jsonb NOT NULL,
    expected jsonb NOT NULL,
    prior jsonb NOT NULL,
    first_attempt timestamptz NOT NULL DEFAULT clock_timestamp(),
    last_attempt timestamptz NOT NULL DEFAULT clock_timestamp(),
    attempts integer NOT NULL DEFAULT 1,
    state text NOT NULL CHECK(state IN ('sent','accepted','confirmed','superseded','held')),
    received_id text,
    problem text,
    FOREIGN KEY (kind,local_id) REFERENCES pilot.todoist_links(kind,local_id),
    CHECK (command->>'uuid'=id::text)
);
CREATE INDEX todoist_in_flight ON pilot.todoist_writes(kind,local_id)
    WHERE state IN ('sent','accepted','held');

-- Closing a dialog is not a decision. A replacement observation closes
-- its predecessor and gives the new evidence its own unguessable ID.
CREATE TABLE pilot.todoist_reviews (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    issue_id uuid NOT NULL REFERENCES pilot.issues(id),
    field text NOT NULL CHECK(field IN ('title','priority','deadline','scheduled','completed')),
    kind text NOT NULL CHECK(kind IN ('conflict','unseen','new_work')),
    evidence jsonb NOT NULL,
    choice text CHECK(choice IN ('local','remote','open','complete','reopen','keep')),
    created_at timestamptz NOT NULL DEFAULT now(),
    decided_at timestamptz,
    resolved_at timestamptz
);
CREATE UNIQUE INDEX todoist_open_review ON pilot.todoist_reviews(issue_id,field) WHERE resolved_at IS NULL;
CREATE TRIGGER changed AFTER INSERT OR UPDATE ON pilot.todoist_reviews
    FOR EACH ROW EXECUTE FUNCTION pilot.changed();
CREATE TRIGGER changed AFTER INSERT OR UPDATE ON pilot.todoist_links
    FOR EACH ROW EXECUTE FUNCTION pilot.changed();
