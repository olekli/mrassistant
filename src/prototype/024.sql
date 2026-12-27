-- Only the current request per context and its bounded in-flight batch are
-- needed for restart and cancellation. No additional copy of mail content.
ALTER TABLE pilot.live ADD COLUMN archive_requests jsonb NOT NULL DEFAULT '{}';
-- Cache checked messages by context and description (or job ID for failures).
ALTER TABLE pilot.sources ADD COLUMN archive_checks jsonb NOT NULL DEFAULT '{}';
