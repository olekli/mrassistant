ALTER TABLE pilot.threads
    DROP CONSTRAINT threads_contexts_check,
    ADD CHECK (cardinality(contexts)>0 AND contexts <@ ARRAY['pilot','studio','personal','bestellungen']);
ALTER TABLE pilot.messages
    DROP CONSTRAINT messages_contexts_check,
    ADD CHECK (cardinality(contexts)>0 AND contexts <@ ARRAY['pilot','studio','personal','bestellungen']);
ALTER TABLE pilot.issues
    DROP CONSTRAINT issues_context_check,
    ADD CHECK (context IN ('pilot','studio','personal','bestellungen'));

-- Retain structured evidence when a message is later assigned to Orders.
-- A NULL override permits automatic matching. An empty array records an
-- explicit unlink, so neither a new reply nor a replay can undo it.
CREATE TABLE pilot.order_evidence (
    message_id text PRIMARY KEY REFERENCES pilot.messages(id) ON DELETE CASCADE,
    facts jsonb NOT NULL CHECK (jsonb_typeof(facts)='object'),
    manual_keys text[],
    problem text
);

-- An invoice may cover several purchases. Links are independent of issue_id,
-- review and Seen. The ledger reads the linked evidence in chronological
-- order so suppressing or correcting a source retracts its derived facts.
CREATE TABLE pilot.order_links (
    message_id text REFERENCES pilot.order_evidence(message_id) ON DELETE CASCADE,
    order_key text NOT NULL,
    PRIMARY KEY (message_id, order_key)
);
CREATE INDEX order_correspondence ON pilot.order_links(order_key);
CREATE TABLE pilot.order_schedule (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    checked_on date NOT NULL
);
-- The order table belongs to a single context. A changed deadline or a
-- different item at the same deadline must still produce its own reminder.
CREATE TABLE pilot.order_reminder_receipts (
    order_key text NOT NULL,
    item_name text NOT NULL,
    return_by date NOT NULL,
    acknowledged_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (order_key,item_name,return_by)
);
