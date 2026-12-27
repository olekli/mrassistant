-- Pin the approved envelope across settings changes, transport and history.
-- Unsent drafts obtain their proposed copy from the selected From account.
ALTER TABLE pilot.drafts ADD COLUMN bcc text
    CHECK (octet_length(bcc) BETWEEN 3 AND 254);
