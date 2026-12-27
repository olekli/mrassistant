-- A committed first-import receipt binds this database to one primary mailbox.
-- Keep local decisions outside the IMAP write queue, even across restarts.
ALTER TABLE pilot.live ADD COLUMN primary_binding text
  CHECK (primary_binding IS NULL OR primary_binding ~ '^[0-9a-f]{64}$');
ALTER TABLE pilot.sources ADD COLUMN local_seen boolean;
