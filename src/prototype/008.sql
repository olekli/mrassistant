-- The visible message note belongs to its source. Its pending instruction
-- belongs to the task and can be consumed without deleting the user's text.
ALTER TABLE pilot.messages ADD COLUMN message_note text;
UPDATE pilot.messages m SET message_note=n.note
FROM pilot.instructions n WHERE n.message_id=m.id AND n.consumed_at IS NULL
  AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender');

-- Use the same eligibility rules for the status counter and the adapter.
-- Include the read siblings of active threads. Old unrelated correspondence
-- remains searchable without being submitted for background analysis.
CREATE FUNCTION pilot.mail_work(process_orders boolean)
RETURNS TABLE(message_id text, extract_order boolean)
LANGUAGE sql STABLE AS $$
    WITH active AS MATERIALIZED (
        SELECT DISTINCT m.thread_id FROM pilot.messages m
        JOIN pilot.sources s ON s.message_id=m.id
        WHERE NOT s.suppressed AND (
            NOT s.historical OR m.issue_id IS NOT NULL OR
            (NOT s.archive_only AND (NOT (m.headers->>'seen')::boolean OR
                                     (process_orders AND 'bestellungen'=ANY(m.contexts))))
        )
    )
    SELECT s.message_id,
        process_orders AND NOT s.extracted AND coalesce('bestellungen'=ANY(m.contexts),false)
    FROM pilot.sources s LEFT JOIN pilot.messages m ON m.id=s.message_id
    WHERE NOT s.suppressed AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
      AND (NOT s.summarized OR (process_orders AND 'bestellungen'=ANY(m.contexts) AND NOT s.extracted))
      AND (NOT s.routed OR m.thread_id IN (SELECT thread_id FROM active))
$$;
CREATE INDEX source_waiting_parents ON pilot.sources(external_id,uid)
    WHERE NOT routed AND NOT suppressed;
CREATE INDEX visible_thread_sources ON pilot.messages(thread_id,id)
    WHERE coalesce(disposition,'') NOT IN ('ignore','ignore-sender');
