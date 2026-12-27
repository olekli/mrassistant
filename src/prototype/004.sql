-- The command line can assign existing projects within its context.
CREATE TABLE pilot.projects (
    context text NOT NULL,
    name text NOT NULL,
    PRIMARY KEY (context,name)
);
INSERT INTO pilot.projects VALUES
    ('pilot','Lichthof'), ('pilot','Reading group'),
    ('studio','Winter catalogue'), ('studio','Workshop'), ('studio','Frame loan'),
    ('personal','Neighbourhood'), ('personal','Garden');

-- Tasks and subtasks have identical fields. Their only distinction is the parent.
ALTER TABLE pilot.issues
    ADD COLUMN revision bigint NOT NULL DEFAULT 1,
    ADD COLUMN parent_id uuid REFERENCES pilot.issues(id) CHECK (parent_id <> id),
    ADD COLUMN project text,
    ADD COLUMN note text,
    ADD COLUMN checklist jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(checklist)='array'),
    ADD COLUMN remote_completed boolean NOT NULL DEFAULT false,
    ADD FOREIGN KEY (context,project) REFERENCES pilot.projects(context,name);

-- A remote task may have already been completed before the upgrade.
UPDATE pilot.issues SET remote_completed=completed WHERE remote_id IS NOT NULL;

-- Only the built-in local history gets sample project and checklist metadata.
-- New sample installations call the same function once per newly imported task.
CREATE FUNCTION pilot.sample_task(task_id uuid, source_id text)
RETURNS void LANGUAGE sql AS $$
    UPDATE pilot.issues SET project=s.project,checklist=s.items::jsonb
    FROM (VALUES
        ('sample-winter-proof-1@pilot.example', 'Winter catalogue',
         '[{"text":"Collect both proofs","done":true},{"text":"Compare blues on paper","done":false},{"text":"Confirm the print run","done":false}]'),
        ('sample-werkstattabend-1@pilot.example', 'Lichthof',
         '[{"text":"Saalnummer prüfen","done":true},{"text":"Wegweiser drucken","done":false}]'),
        ('sample-press-bearing-1@pilot.example', 'Workshop',
         '[{"text":"Locate the spacer kit","done":false},{"text":"Test the rollers","done":false}]'),
        ('sample-reader-interviews-1@pilot.example', 'Reading group', '[]'),
        ('sample-swap-stamps-1@pilot.example', 'Neighbourhood', '[]'),
        ('sample-brass-keys-1@pilot.example', 'Lichthof', '[]')
    ) AS s(source,project,items)
    WHERE id=task_id AND s.source=source_id;
$$;

SELECT pilot.sample_task(t.issue_id,m.id)
FROM pilot.messages m JOIN pilot.threads t ON t.id=m.thread_id
WHERE m.id LIKE 'sample-%-1@pilot.example' AND t.issue_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM pilot.outbox o WHERE o.issue_id=t.issue_id);

-- Both external edits and local commands invalidate stale task editors.
CREATE FUNCTION pilot.task_revised() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.revision := OLD.revision + 1;
    RETURN NEW;
END;
$$;
CREATE TRIGGER task_revised BEFORE UPDATE ON pilot.issues
FOR EACH ROW EXECUTE FUNCTION pilot.task_revised();
