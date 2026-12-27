-- Replies follow their source message. A new outgoing message has no
-- source, so allow it to name an existing task explicitly while unsent.
ALTER TABLE pilot.drafts
    ADD COLUMN task_id uuid REFERENCES pilot.issues(id),
    ADD CHECK (task_id IS NULL OR source IS NULL);

-- Only the existing positive delivery trigger creates a route for answers.
-- From then on follow the thread, including any later manual corrections.
CREATE OR REPLACE FUNCTION pilot.outgoing_thread() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO pilot.threads(id,contexts,issue_id)
        VALUES(NEW.id,ARRAY[NEW.session_context],NEW.task_id);
    RETURN NULL;
END;
$$;

CREATE OR REPLACE VIEW pilot.draft_scope AS
SELECT d.id, coalesce(d.session_context,i.context) AS context,
       coalesce(m.thread_id,d.id) AS thread_id,
       CASE WHEN d.session_context IS NULL OR d.session_context=i.context
            THEN 'PILOT-'||i.number END AS task_key,
       coalesce(d.subject,m.headers->>'subject','') AS subject,
       (d.state='ready' AND d.review_revision IS NOT DISTINCT FROM d.revision) AS requested
FROM pilot.drafts d
LEFT JOIN pilot.messages m ON m.id=d.source
LEFT JOIN pilot.sources s ON s.message_id=m.id
LEFT JOIN pilot.threads t ON d.source IS NULL AND d.state='sent'
    AND t.id=d.id AND d.session_context=ANY(t.contexts)
LEFT JOIN pilot.issues i ON i.id=CASE WHEN d.source IS NOT NULL THEN m.issue_id
    WHEN d.state='sent' THEN t.issue_id ELSE d.task_id END
WHERE d.state<>'discarded' AND (d.source IS NULL OR (
    coalesce(d.session_context,i.context)=ANY(m.contexts) AND NOT s.suppressed
    AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
));
