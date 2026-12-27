-- Only a newly confirmed needs-reply with a note gets a row. Its id also
-- identifies the immutable instruction, even after a task update consumes it.
ALTER TABLE pilot.live ADD COLUMN reply_senders text[] NOT NULL DEFAULT '{}',
    ADD COLUMN sender_checked timestamptz;
CREATE TABLE pilot.drafts (
    id uuid PRIMARY KEY REFERENCES pilot.instructions(id),
    source text NOT NULL REFERENCES pilot.messages(id),
    state text NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending','failed','ready','queued','sending','sent','unknown','discarded')),
    revision bigint NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL DEFAULT now(),
    changed_at timestamptz NOT NULL DEFAULT now(),
    lease_until timestamptz,
    sender text,
    identities text[] NOT NULL DEFAULT '{}',
    recipient text,
    subject text,
    parent text,
    refs text[] NOT NULL DEFAULT '{}',
    body text CHECK (octet_length(body) BETWEEN 1 AND 32768),
    problem text,
    CHECK (state NOT IN ('ready','queued','sending','sent','unknown') OR
        (body IS NOT NULL AND recipient IS NOT NULL AND subject IS NOT NULL)),
    CHECK (state NOT IN ('queued','sending','sent','unknown') OR sender IS NOT NULL)
);
CREATE UNIQUE INDEX one_active_reply ON pilot.drafts(source)
    WHERE state NOT IN ('discarded','sent');
CREATE INDEX reply_work ON pilot.drafts(state,created_at);
CREATE UNIQUE INDEX outgoing_id ON pilot.drafts(
    ('reply.' || id::text || '@' || split_part(sender,'@',2))
) WHERE state='sent';
-- Idle polls must not invalidate the reader's snapshot.
CREATE TRIGGER changed AFTER INSERT OR UPDATE ON pilot.drafts
    FOR EACH ROW EXECUTE FUNCTION pilot.changed();

-- A draft follows the source across task changes. Invalidate open editors,
-- unclaimed approvals and model leases when the association changes.
CREATE FUNCTION pilot.reply_source_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.disposition IN ('ignore','ignore-sender') THEN
        UPDATE pilot.drafts SET state='discarded', revision=revision+1, body=NULL,
            changed_at=now(), lease_until=NULL
        WHERE source=NEW.id AND state IN ('pending','ready','failed','queued');
    ELSIF OLD.issue_id IS DISTINCT FROM NEW.issue_id THEN
        UPDATE pilot.drafts SET revision=revision+1, changed_at=now(), lease_until=NULL,
            state=CASE WHEN state='queued' THEN 'ready' ELSE state END
        WHERE source=NEW.id AND state IN ('pending','ready','failed','queued');
    ELSIF OLD.message_note IS DISTINCT FROM NEW.message_note THEN
        -- Only outstanding generation can follow a correction. Once a body
        -- exists a note edit must never overwrite it.
        UPDATE pilot.drafts SET revision=revision+1, changed_at=now(), lease_until=NULL,
            state=CASE WHEN NEW.message_note IS NULL THEN 'discarded' ELSE state END
        WHERE source=NEW.id AND state IN ('pending','failed');
    END IF;
    RETURN NULL;
END;
$$;
CREATE TRIGGER reply_source_changed AFTER UPDATE OF issue_id,disposition,message_note ON pilot.messages
    FOR EACH ROW EXECUTE FUNCTION pilot.reply_source_changed();

-- Never infer a sending identity from a domain, context or display name.
CREATE FUNCTION pilot.reply_identity(accounts text[], hints text[]) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN cardinality(accounts)=1 THEN accounts[1]
        WHEN count(*)=1 THEN min(address) END
    FROM unnest(accounts) address WHERE address=ANY(hints)
$$;
