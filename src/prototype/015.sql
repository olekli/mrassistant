-- No backfill. The only writer is an explicit preference confirmation on
-- the reader socket. Unconfirmed suggestions are computed on demand.
CREATE TABLE pilot.contact_preferences (
    context text NOT NULL REFERENCES pilot.contexts(name),
    sender text NOT NULL,
    recipient text NOT NULL,
    style jsonb NOT NULL CHECK (jsonb_typeof(style) = 'object'),
    version uuid NOT NULL,
    confirmed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (context, sender, recipient)
);
CREATE INDEX sent_correspondence ON pilot.drafts (sender, recipient, changed_at DESC)
    WHERE state = 'sent';
