-- Never infer recipients from the message being answered. Existing drafts
-- and generated replies start without any carbon copies.
ALTER TABLE pilot.drafts ADD COLUMN cc text[] NOT NULL DEFAULT '{}'
    CHECK (cardinality(cc) <= 20 AND array_position(cc, NULL) IS NULL);
