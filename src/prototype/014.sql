-- A session can write a draft without creating an instruction, a mailbox
-- record or a task. Keep the existing instruction FK for generated replies.
ALTER TABLE pilot.drafts
    ADD COLUMN session_context text REFERENCES pilot.contexts(name),
    ADD COLUMN review_revision bigint,
    ALTER COLUMN source DROP NOT NULL,
    DROP CONSTRAINT drafts_id_fkey,
    ADD COLUMN instruction_id uuid GENERATED ALWAYS AS
        (CASE WHEN session_context IS NULL THEN id END) STORED REFERENCES pilot.instructions(id),
    ADD CHECK (session_context IS NOT NULL OR source IS NOT NULL),
    ADD CHECK (session_context IS NULL OR state NOT IN ('pending','failed')),
    ADD CHECK (source IS NOT NULL OR (parent IS NULL AND cardinality(refs)=0));

-- A reply generated for a task follows the task link. A session draft belongs
-- only to the context in which it was written, even on shared mail. Both lose
-- access to a source that is hidden or no longer in scope. The same predicate
-- gates the UI, session tools, human approval and the private sender.
CREATE VIEW pilot.draft_scope AS
SELECT d.id, coalesce(d.session_context,i.context) AS context,
       coalesce(m.thread_id,d.id) AS thread_id,
       CASE WHEN d.session_context IS NULL OR d.session_context=i.context
            THEN 'PILOT-'||i.number END AS task_key,
       coalesce(d.subject,m.headers->>'subject','') AS subject,
       (d.state='ready' AND d.review_revision IS NOT DISTINCT FROM d.revision) AS requested
FROM pilot.drafts d
LEFT JOIN pilot.messages m ON m.id=d.source
LEFT JOIN pilot.sources s ON s.message_id=m.id
LEFT JOIN pilot.issues i ON m.issue_id=i.id
WHERE d.state<>'discarded' AND (d.source IS NULL OR (
    coalesce(d.session_context,i.context)=ANY(m.contexts) AND NOT s.suppressed
    AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
));

-- Retire a withdrawn session reply like an ignored one. In particular, a
-- later correction must never restore a stale approval or block a new draft.
CREATE FUNCTION pilot.session_source_moved() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE pilot.drafts SET revision=revision+1,changed_at=now(),
        body=NULL,state='discarded'
    WHERE source=NEW.id AND session_context IS NOT NULL
      AND NOT session_context=ANY(NEW.contexts) AND state IN ('ready','queued');
    RETURN NULL;
END;
$$;
CREATE TRIGGER session_source_moved AFTER UPDATE OF contexts ON pilot.messages
    FOR EACH ROW WHEN (OLD.contexts IS DISTINCT FROM NEW.contexts)
    EXECUTE FUNCTION pilot.session_source_moved();

-- Only a positive delivery receipt creates a route for incoming answers to
-- an original message. The outgoing Message-ID contains this same UUID.
CREATE FUNCTION pilot.outgoing_thread() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO pilot.threads(id,contexts) VALUES(NEW.id,ARRAY[NEW.session_context]);
    RETURN NULL;
END;
$$;
CREATE TRIGGER outgoing_thread AFTER UPDATE OF state ON pilot.drafts
    FOR EACH ROW WHEN (NEW.source IS NULL AND NEW.state='sent' AND OLD.state='sending')
    EXECUTE FUNCTION pilot.outgoing_thread();
