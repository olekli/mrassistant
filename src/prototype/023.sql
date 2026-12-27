-- Evidence belongs to one source message. NULL means no evidence yet.
-- Explicit removal or a negative analysis leaves [] to prevent automatic re-entry.
-- A single mail may carry several invoices or both an invoice and a receipt.
ALTER TABLE pilot.messages ADD COLUMN finance_documents jsonb
    CHECK (jsonb_typeof(finance_documents)='array'
           AND jsonb_array_length(finance_documents)<=16);

-- Resolve the ledger by its role in the catalog, including existing
-- installations whose orders context is named bestellungen.
ALTER TABLE pilot.contexts ADD COLUMN ledger text CHECK (ledger IN ('orders','invoices'));
CREATE UNIQUE INDEX one_context_per_ledger ON pilot.contexts(ledger) WHERE NOT archived;
UPDATE pilot.contexts SET ledger='orders' WHERE name='bestellungen' AND NOT managed;

CREATE OR REPLACE FUNCTION pilot.mail_work(process_orders boolean)
RETURNS TABLE(message_id text, extract_order boolean)
LANGUAGE sql STABLE AS $$
    WITH active AS MATERIALIZED (
        SELECT DISTINCT m.thread_id FROM pilot.messages m
        JOIN pilot.sources s ON s.message_id=m.id
        WHERE NOT s.suppressed AND (
            NOT s.historical OR m.issue_id IS NOT NULL OR
            (NOT s.archive_only AND (NOT (m.headers->>'seen')::boolean OR
                                     (process_orders AND (SELECT name FROM pilot.contexts WHERE ledger='orders' AND NOT archived)=ANY(m.contexts))))
        )
    )
    SELECT s.message_id,
        process_orders AND NOT s.extracted AND coalesce((SELECT name FROM pilot.contexts WHERE ledger='orders' AND NOT archived)=ANY(m.contexts),false)
    FROM pilot.sources s LEFT JOIN pilot.messages m ON m.id=s.message_id
    WHERE NOT s.suppressed AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
      AND (NOT s.summarized OR (process_orders AND (SELECT name FROM pilot.contexts WHERE ledger='orders' AND NOT archived)=ANY(m.contexts) AND NOT s.extracted))
      AND (NOT s.routed OR m.thread_id IN (SELECT thread_id FROM active))
$$;
