-- Trial annotations are independent of disposition, task links and IMAP flags.
-- Sources are immutable by local key and content fingerprint. Each vector's
-- attempt identifies its model and preparation version in model_calls.
ALTER TABLE pilot.live ADD COLUMN similarity_checked timestamptz;
ALTER TABLE pilot.sources
    ADD COLUMN similar_example boolean NOT NULL DEFAULT false,
    ADD COLUMN embedding real[] CHECK (array_ndims(embedding)=1 AND cardinality(embedding)=1024),
    ADD COLUMN embedding_attempt uuid REFERENCES pilot.model_calls(id),
    ADD COLUMN embedding_tries smallint NOT NULL DEFAULT 0,
    ADD COLUMN embedding_retry timestamptz,
    ADD COLUMN similarity_score real CHECK (similarity_score BETWEEN -1 AND 1),
    ADD CHECK (embedding IS NULL OR embedding_attempt IS NOT NULL),
    ADD CHECK (NOT similar_example OR sender IS NOT NULL);
CREATE INDEX similarity_examples ON pilot.sources(sender) WHERE similar_example;
CREATE UNIQUE INDEX embedding_attempt ON pilot.sources(embedding_attempt) WHERE embedding_attempt IS NOT NULL;
CREATE INDEX embedding_expired ON pilot.sources(embedding_retry)
    WHERE embedding_tries>=3 AND embedding IS NULL;
CREATE TRIGGER similarity_changed AFTER UPDATE ON pilot.sources FOR EACH ROW
    WHEN (OLD.similar_example IS DISTINCT FROM NEW.similar_example
       OR OLD.similarity_score IS DISTINCT FROM NEW.similarity_score
       OR (OLD.similar_example AND OLD.embedding_retry IS DISTINCT FROM NEW.embedding_retry))
    EXECUTE FUNCTION pilot.changed();

-- The standalone embeddings service has no EU routing guarantee. Keep
-- migration 012's existing region constraint intact for every other activity.
DO $$
DECLARE route name;
BEGIN
    SELECT conname INTO STRICT route FROM pg_constraint
    WHERE conrelid='pilot.model_calls'::regclass AND contype='c'
      AND pg_get_constraintdef(oid) LIKE '%region%requested_model%';
    EXECUTE format('ALTER TABLE pilot.model_calls DROP CONSTRAINT %I', route);
END;
$$;
ALTER TABLE pilot.model_calls
    DROP CONSTRAINT model_calls_activity_check,
    ADD CHECK (activity IN ('mail_classify','mail_summary','order_extract','thread_summary',
        'task_update','project_assign','reply_draft','mail_embed')),
    ADD CONSTRAINT model_route CHECK (CASE WHEN activity='mail_embed' THEN
        provider='mistral' AND region IS NULL AND NOT gdpr_strict
        AND requested_model IS NOT DISTINCT FROM 'mistral-embed'
        AND policy_revision IS NOT DISTINCT FROM 'mail-v1' AND effort IS NULL
        AND (ok IS NOT TRUE OR model IS NOT DISTINCT FROM requested_model)
        AND (total_tokens IS NULL OR (total_tokens=input_tokens AND output_tokens=0))
    ELSE
        (provider='codex' AND num_nonnulls(region,requested_model,effort,policy_revision,estimated_cost_nanos)=0)
        OR (provider='mistral' AND region IS NOT DISTINCT FROM 'eu'
            AND num_nonnulls(requested_model,effort,policy_revision)=3
            AND (total_tokens IS NULL OR total_tokens=input_tokens+output_tokens)
            AND (ok IS NOT TRUE OR model IS NOT DISTINCT FROM requested_model))
    END);
