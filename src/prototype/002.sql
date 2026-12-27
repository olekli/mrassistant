-- Once a create receipt exists it must survive a task move or deletion.
-- Reconciliation of a linked task is separate from holding an unsent create.
ALTER TABLE pilot.issues ADD COLUMN remote_problem text
    CHECK (remote_problem IS NULL OR remote_id IS NOT NULL);
