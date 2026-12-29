-- Only new, explicit needs-action decisions are eligible. No historical
-- correspondence or prior annotations are enqueued by this migration.
ALTER TABLE pilot.issues
    ADD COLUMN route_message text REFERENCES pilot.messages(id),
    ADD COLUMN clarification jsonb CHECK (jsonb_typeof(clarification)='object'),
    ADD COLUMN merged_into uuid REFERENCES pilot.issues(id),
    ADD CHECK (merged_into IS NULL OR
        (merged_into<>id AND completed AND route_message IS NULL AND clarification IS NULL));
CREATE INDEX pending_task_routes ON pilot.issues(route_message) WHERE route_message IS NOT NULL;

-- A manual reassignment or suppression withdraws a pending decision. Even
-- reattaching the same message later must not revive the original request.
CREATE FUNCTION pilot.withdraw_task_route() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE pilot.issues SET route_message=NULL,clarification=NULL
    WHERE id=OLD.issue_id AND (route_message=OLD.id OR clarification->>'message'=OLD.id);
    RETURN NULL;
END;
$$;
CREATE TRIGGER withdraw_task_route AFTER UPDATE ON pilot.messages
    FOR EACH ROW WHEN (OLD.issue_id IS NOT NULL AND NEW.issue_id IS DISTINCT FROM OLD.issue_id)
    EXECUTE FUNCTION pilot.withdraw_task_route();
