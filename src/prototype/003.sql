-- A thread provides the route for new arrivals. Store the effective route on
-- each message so a correction need not rewrite older correspondence.
ALTER TABLE pilot.threads
    DROP CONSTRAINT threads_issue_id_key,
    ADD COLUMN contexts text[] NOT NULL DEFAULT '{pilot}'
        CHECK (cardinality(contexts)>0 AND contexts <@ ARRAY['pilot','studio','personal']);
ALTER TABLE pilot.issues ADD COLUMN context text NOT NULL DEFAULT 'pilot'
    CHECK (context IN ('pilot','studio','personal'));
ALTER TABLE pilot.messages
    DROP CONSTRAINT messages_disposition_check,
    ADD CONSTRAINT messages_disposition_check
        CHECK (disposition IN ('needs-reply','needs-action','acknowledge',
                               'ignore','ignore-sender','assign-task')),
    ADD COLUMN contexts text[] NOT NULL DEFAULT '{pilot}'
        CHECK (cardinality(contexts)>0 AND contexts <@ ARRAY['pilot','studio','personal']),
    ADD COLUMN reviewed_contexts text[] NOT NULL DEFAULT '{}'
        CHECK (reviewed_contexts <@ contexts),
    ADD COLUMN issue_id uuid REFERENCES pilot.issues(id),
    ADD COLUMN detached boolean NOT NULL DEFAULT false;
CREATE INDEX task_messages ON pilot.messages(issue_id);
CREATE TABLE pilot.ignored_senders (address text PRIMARY KEY);

-- Only the built-in examples change context in an existing pilot. Their
-- source files and IDs remain byte-for-byte identical on replay.
CREATE FUNCTION pilot.sample_context(source_id text)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE
        WHEN source_id IN ('sample-winter-proof-1@pilot.example',
                           'sample-press-bearing-1@pilot.example',
                           'sample-gallery-walk-1@pilot.example',
                           'sample-darkroom-receipt-1@pilot.example',
                           'sample-loan-certificate-1@pilot.example') THEN 'studio'
        WHEN source_id IN ('sample-roof-garden-1@pilot.example',
                           'sample-sunday-table-1@pilot.example',
                           'sample-swap-stamps-1@pilot.example',
                           'sample-window-table-1@pilot.example') THEN 'personal'
    END;
$$;
UPDATE pilot.threads t SET contexts=ARRAY[pilot.sample_context(m.id)]
FROM pilot.messages m WHERE m.thread_id=t.id AND pilot.sample_context(m.id) IS NOT NULL;
UPDATE pilot.issues i SET context=t.contexts[1] FROM pilot.threads t WHERE t.issue_id=i.id;
UPDATE pilot.messages m SET contexts=t.contexts, issue_id=t.issue_id,
    reviewed_contexts=CASE WHEN m.disposition IS NULL THEN '{}' ELSE t.contexts END
FROM pilot.threads t WHERE t.id=m.thread_id;

-- An unlinked message keeps its own note. With no task link that note is
-- absent from task updates. In v1/v2 a review and its instruction shared the
-- exact transaction timestamp, disposition, and task. Leave ambiguous legacy
-- notes on the task instead of attributing them to the wrong message.
ALTER TABLE pilot.instructions
    ALTER COLUMN issue_id DROP NOT NULL,
    ADD COLUMN message_id text REFERENCES pilot.messages(id),
    ADD CHECK (message_id IS NOT NULL OR issue_id IS NOT NULL);
WITH matches AS (
    SELECT n.id,min(m.id) AS message_id
    FROM pilot.instructions n JOIN pilot.commands c ON c.id=n.id
    JOIN pilot.messages m ON m.issue_id=n.issue_id AND m.reviewed_at=n.created_at
        AND m.disposition=c.result->>'action'
    GROUP BY n.id HAVING count(*)=1
)
UPDATE pilot.instructions n SET message_id=matches.message_id
FROM matches WHERE matches.id=n.id;
CREATE UNIQUE INDEX one_pending_note_per_message ON pilot.instructions(message_id)
    WHERE consumed_at IS NULL;
