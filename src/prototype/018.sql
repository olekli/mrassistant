-- A Slack thread is one reviewable item. Keep its full transcript separate
-- from both the page of headers and the Maildir/IMAP source inventory.
CREATE TABLE pilot.slack_threads (
    message_id text PRIMARY KEY REFERENCES pilot.messages(id),
    workspace_id text NOT NULL,
    channel_id text NOT NULL,
    thread_ts text NOT NULL,
    metadata jsonb NOT NULL,
    posts jsonb NOT NULL CHECK (jsonb_typeof(posts)='array'),
    latest_incoming bigint NOT NULL,
    manual boolean NOT NULL DEFAULT false,
    archive_only boolean NOT NULL DEFAULT false,
    UNIQUE (workspace_id, channel_id, thread_ts)
);

-- A task title can outlive its original message link. Keep tasks created
-- from external sources out of automatic project and model requests.
ALTER TABLE pilot.issues ADD COLUMN external_origin boolean NOT NULL DEFAULT false;

-- Page counts and individual thread search use the same visibility rule.
-- Missing transcripts are Slack deletions or explicitly ignored conversations.
CREATE VIEW pilot.readable_messages AS
SELECT m.* FROM pilot.messages m
WHERE m.disposition IS DISTINCT FROM 'ignore-sender'
  AND EXISTS (SELECT FROM pilot.contexts c WHERE c.name=ANY(m.contexts) AND NOT c.archived)
  AND NOT EXISTS (SELECT FROM pilot.slack_threads sl WHERE sl.message_id=m.id AND sl.posts='[]');
