-- Maintain an independent read-only INBOX checkpoint per user-configured
-- account. UIDs from these accounts never enter the primary IMAP queue.
CREATE TABLE pilot.account_inboxes (
    account text PRIMARY KEY,
    binding text NOT NULL,
    validity bigint NOT NULL CHECK (validity BETWEEN 1 AND 4294967295),
    last_uid bigint NOT NULL CHECK (last_uid BETWEEN 0 AND 4294967295)
);

-- Store the sanitized reader projections only. No raw MIME or credentials.
CREATE TABLE pilot.account_messages (
    message_id text PRIMARY KEY REFERENCES pilot.messages(id),
    account text NOT NULL REFERENCES pilot.account_inboxes(account),
    uid bigint NOT NULL CHECK (uid BETWEEN 1 AND 4294967295),
    external_id text,
    body text NOT NULL,
    details jsonb NOT NULL,
    manual boolean NOT NULL DEFAULT false,
    UNIQUE (account, uid)
);
CREATE INDEX account_parents ON pilot.account_messages(account,external_id);

ALTER TABLE pilot.calendars ADD COLUMN account_binding text;
