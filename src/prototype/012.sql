-- Preserve all subscription receipts. Breakdowns that an API does not
-- report remain NULL even when the input, output and total are known.
-- PostgreSQL generates names for the old multi-column checks. Match
-- the all-or-none check itself and leave the cached-token bounds intact.
DO $$
DECLARE old_check name;
BEGIN
    SELECT conname INTO STRICT old_check FROM pg_constraint
    WHERE conrelid='pilot.model_calls'::regclass AND contype='c'
      AND pg_get_constraintdef(oid) LIKE '%num_nonnulls(input_tokens, cached_input_tokens,%';
    EXECUTE format('ALTER TABLE pilot.model_calls DROP CONSTRAINT %I',old_check);
END;
$$;
ALTER TABLE pilot.model_calls
    DROP CONSTRAINT model_calls_provider_check,
    ADD CHECK (provider IN ('codex','mistral')),
    ADD COLUMN region text,
    ADD COLUMN requested_model text CHECK (requested_model COLLATE "C" ~ '^[A-Za-z0-9._/-]{1,128}$'),
    ADD COLUMN effort text CHECK (effort IN ('low','medium','high','none')),
    ADD COLUMN policy_revision text CHECK (policy_revision COLLATE "C" ~ '^[A-Za-z0-9._-]{1,64}$'),
    ADD COLUMN price_revision text CHECK (price_revision COLLATE "C" ~ '^[A-Za-z0-9._-]{1,64}$'),
    ADD COLUMN estimated_cost_nanos bigint CHECK (estimated_cost_nanos>=0),
    ADD COLUMN elapsed_ms integer CHECK (elapsed_ms>=0),
    ADD COLUMN outcome text CHECK (outcome IN ('completed','not_dispatched','rejected','invalid_output','unknown')),
    ADD COLUMN error_code text CHECK (error_code COLLATE "C" ~ '^[a-z_]{1,40}$'),
    ADD CHECK (num_nonnulls(input_tokens,output_tokens,total_tokens) IN (0,3)
        AND (input_tokens IS NOT NULL OR num_nonnulls(cached_input_tokens,cache_write_input_tokens,reasoning_output_tokens)=0)),
    ADD CHECK ((provider='codex' AND num_nonnulls(region,requested_model,effort,policy_revision,estimated_cost_nanos)=0)
        OR (provider='mistral' AND region IS NOT DISTINCT FROM 'eu'
            AND num_nonnulls(requested_model,effort,policy_revision)=3
            AND (total_tokens IS NULL OR total_tokens=input_tokens+output_tokens)
            AND (ok IS NOT TRUE OR model IS NOT DISTINCT FROM requested_model))),
    ADD CHECK ((price_revision IS NULL)=(estimated_cost_nanos IS NULL)
        AND (estimated_cost_nanos IS NULL OR total_tokens IS NOT NULL)),
    ADD CHECK (outcome IS NULL OR (ok IS NOT NULL AND ok=(outcome='completed')));

ALTER TABLE pilot.live
    ADD COLUMN inference_mode text CHECK (inference_mode IN ('off','codex','broker')),
    ADD COLUMN inference_checked timestamptz,
    ADD COLUMN inference_revision text,
    ADD COLUMN inference_blocked jsonb NOT NULL DEFAULT '{}';
ALTER TABLE pilot.work_failures
    ADD COLUMN attempt_id uuid REFERENCES pilot.model_calls(id),
    ADD COLUMN attempts integer NOT NULL DEFAULT 0,
    ADD COLUMN failure text;
ALTER TABLE pilot.sources ADD COLUMN analysis_attempt uuid REFERENCES pilot.model_calls(id);
ALTER TABLE pilot.drafts
    ADD COLUMN generation_attempt uuid REFERENCES pilot.model_calls(id),
    ADD COLUMN retry_at timestamptz NOT NULL DEFAULT now();

-- The binding is owned by a single leased revision. A user edit, discard,
-- reassignment or retry invalidates it through the existing revision triggers.
CREATE FUNCTION pilot.release_generation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.generation_attempt=NULL;
    IF NEW.state='pending' AND NEW.retry_at=OLD.retry_at THEN
        NEW.retry_at=now();
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER release_generation BEFORE UPDATE OF revision ON pilot.drafts
    FOR EACH ROW WHEN (OLD.revision IS DISTINCT FROM NEW.revision)
    EXECUTE FUNCTION pilot.release_generation();
