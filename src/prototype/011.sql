-- One attempt per batch. A durable start survives worker interruption.
-- Null counters mean unknown. Cached input and reasoning are breakdowns,
-- never additions to the provider's total. No content or message IDs.
CREATE TABLE pilot.model_calls (
    id uuid PRIMARY KEY,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    provider text NOT NULL DEFAULT 'codex' CHECK (provider='codex'),
    activity text NOT NULL CHECK (activity IN (
        'mail_classify','mail_summary','order_extract','thread_summary',
        'task_update','project_assign','reply_draft'
    )),
    context text REFERENCES pilot.contexts(name),
    items integer NOT NULL CHECK (items>0),
    model text CHECK (model COLLATE "C" ~ '^[A-Za-z0-9._/-]{1,128}$'),
    ok boolean,
    input_tokens bigint CHECK (input_tokens>=0),
    cached_input_tokens bigint CHECK (cached_input_tokens BETWEEN 0 AND input_tokens),
    cache_write_input_tokens bigint CHECK (cache_write_input_tokens>=0),
    output_tokens bigint CHECK (output_tokens>=0),
    reasoning_output_tokens bigint CHECK (reasoning_output_tokens BETWEEN 0 AND output_tokens),
    total_tokens bigint CHECK (total_tokens>=0),
    CHECK (num_nonnulls(input_tokens,cached_input_tokens,cache_write_input_tokens,
                        output_tokens,reasoning_output_tokens,total_tokens) IN (0,6)),
    CHECK ((finished_at IS NULL AND ok IS NULL AND model IS NULL AND total_tokens IS NULL)
           OR (finished_at IS NOT NULL AND ok IS NOT NULL))
);
CREATE INDEX model_call_window ON pilot.model_calls(started_at);
-- Metering must not invalidate the reader's mail or task snapshot.
