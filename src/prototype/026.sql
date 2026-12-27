-- Proposals and confirmed documents have independent versions. A model
-- can stage one proposal, but drafting reads only the confirmed body.
CREATE TABLE pilot.recipient_notes (
    context text NOT NULL REFERENCES pilot.contexts(name),
    recipient text NOT NULL,
    body text CHECK (octet_length(body) BETWEEN 1 AND 8000),
    version uuid,
    confirmed_at timestamptz,
    proposal text CHECK (octet_length(proposal) BETWEEN 1 AND 8000),
    proposal_version uuid,
    CHECK (body IS NOT NULL OR proposal IS NOT NULL),
    CHECK ((body IS NULL) = (version IS NULL)),
    CHECK ((body IS NULL) = (confirmed_at IS NULL)),
    CHECK ((proposal IS NULL) = (proposal_version IS NULL)),
    PRIMARY KEY (context, recipient)
);
