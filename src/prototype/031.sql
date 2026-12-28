-- Earlier reviews on Slack and secondary accounts kept local notes only.
-- Do not infer consent for a historical upload from their pending status.
ALTER TABLE pilot.instructions ADD COLUMN immediate boolean NOT NULL DEFAULT false;
ALTER TABLE pilot.issues
    ADD COLUMN note_origin text CHECK (note_origin IN ('reader','session')),
    -- NULL permits recognition of legacy copies without revising old tasks.
    ADD COLUMN summary_from_mail boolean;
