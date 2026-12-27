ALTER TABLE pilot.contexts ADD COLUMN gdpr_strict boolean NOT NULL DEFAULT false;
ALTER TABLE pilot.model_calls ADD COLUMN gdpr_strict boolean NOT NULL DEFAULT false,
    ADD CHECK (NOT gdpr_strict OR provider = 'mistral');
ALTER TABLE pilot.messages ADD COLUMN excluded_contexts text[] NOT NULL DEFAULT '{}';
ALTER TABLE pilot.threads ADD COLUMN excluded_contexts text[] NOT NULL DEFAULT '{}';

CREATE FUNCTION pilot.strict_contexts(tags text[]) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT coalesce(cardinality(tags), 0) = 0 OR EXISTS (
        SELECT FROM unnest(tags) AS t(tag) LEFT JOIN pilot.contexts c ON c.name = t.tag
        WHERE c.gdpr_strict IS DISTINCT FROM false
    )
$$;

-- Use the existing BEFORE triggers on both tables, including imports and
-- user corrections. Only active memberships drive routing, triage and jobs.
-- Excluded names are explanatory metadata, never automatic future grants.
CREATE OR REPLACE FUNCTION pilot.check_membership() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    kept text[];
    skipped text[];
BEGIN
    SELECT array_agg(t.name ORDER BY t.pos) FILTER (WHERE c.gdpr_strict),
           array_agg(t.name ORDER BY t.pos) FILTER (WHERE NOT c.gdpr_strict)
      INTO kept, skipped
      FROM unnest(NEW.contexts) WITH ORDINALITY t(name,pos)
      JOIN pilot.contexts c ON c.name=t.name;
    IF cardinality(NEW.contexts) <> (SELECT count(*) FROM pilot.contexts WHERE name=ANY(NEW.contexts)) THEN
        RAISE EXCEPTION 'Invalid or duplicate message context';
    END IF;
    IF kept IS NOT NULL THEN
        NEW.contexts := kept;
        NEW.excluded_contexts := ARRAY(
            SELECT name FROM unnest(NEW.excluded_contexts || coalesce(skipped, '{}'))
                WITH ORDINALITY AS removed(name,pos)
            WHERE NOT name=ANY(kept) GROUP BY name ORDER BY min(pos)
        );
    ELSE
        NEW.excluded_contexts := '{}';
    END IF;
    IF NEW.issue_id IS NOT NULL AND NOT EXISTS (
        SELECT FROM pilot.issues WHERE id=NEW.issue_id AND context=ANY(NEW.contexts)
    ) THEN
        NEW.issue_id := NULL;
    END IF;
    IF TG_TABLE_NAME='messages' THEN
        NEW.reviewed_contexts := ARRAY(
            SELECT name FROM unnest(NEW.reviewed_contexts) name WHERE name=ANY(NEW.contexts)
        );
    END IF;
    RETURN NEW;
END;
$$;
