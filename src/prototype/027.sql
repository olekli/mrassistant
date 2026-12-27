-- The only authority for interactive context pods. The reader and the
-- machine-only coordinator connect to distinct Unix sockets.
CREATE TABLE pilot.workspaces (
    context text PRIMARY KEY REFERENCES pilot.contexts(name),
    workspace uuid UNIQUE NOT NULL,
    generation uuid NOT NULL,
    route text NOT NULL CHECK (route IN ('pod','disabled','legacy')),
    providers text[] NOT NULL CHECK (providers <@ ARRAY['codex','vibe']),
    repository text UNIQUE,
    strict boolean NOT NULL,
    policy jsonb NOT NULL,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE pilot.sessions (
    id uuid PRIMARY KEY,
    context text NOT NULL REFERENCES pilot.workspaces(context),
    generation uuid NOT NULL,
    provider text NOT NULL CHECK (provider IN ('codex','vibe')),
    pod uuid UNIQUE,
    epoch uuid,
    state text NOT NULL CHECK (state IN ('starting','running','draining','closed')),
    opened timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires timestamptz NOT NULL DEFAULT clock_timestamp()+interval '8 hours',
    heartbeat timestamptz,
    detached timestamptz DEFAULT clock_timestamp(),
    handle uuid,
    verified timestamptz,
    reason text,
    CHECK ((pod IS NULL) = (epoch IS NULL)),
    CHECK (state <> 'running' OR pod IS NOT NULL),
    CHECK (state='running' OR handle IS NULL)
);
CREATE UNIQUE INDEX one_session_per_context ON pilot.sessions(context) WHERE state <> 'closed';
CREATE INDEX session_history ON pilot.sessions(context, opened DESC);
CREATE TABLE pilot.session_tickets (
    digest text PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES pilot.sessions(id),
    expires timestamptz NOT NULL DEFAULT clock_timestamp()+interval '30 seconds',
    expected_handle uuid
);
CREATE TABLE pilot.session_lookups (
    session_id uuid PRIMARY KEY REFERENCES pilot.sessions(id),
    proof text NOT NULL,
    recipient text NOT NULL,
    sender text,
    source text,
    mail_revision bigint,
    draft uuid,
    draft_revision bigint,
    notes_version uuid,
    expires timestamptz NOT NULL DEFAULT clock_timestamp()+interval '5 minutes'
);
CREATE TABLE pilot.session_receipts (
    request uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES pilot.sessions(id),
    operation text NOT NULL,
    fingerprint text NOT NULL,
    result jsonb,
    created timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE pilot.session_reviews (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES pilot.sessions(id),
    kind text NOT NULL CHECK (kind IN ('export','git','archive','calendar','ledger')),
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    details jsonb NOT NULL,
    state text NOT NULL CHECK (state IN ('pending','rejected','expired','approved','claimed','complete','failed','uncertain','conflict')),
    created timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires timestamptz NOT NULL DEFAULT clock_timestamp()+interval '1 hour',
    claimed timestamptz,
    result jsonb
);
CREATE INDEX session_write_budget ON pilot.session_receipts(session_id, created);
CREATE INDEX session_pending_reviews ON pilot.session_reviews(state,created);
CREATE TABLE pilot.session_git (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES pilot.sessions(id),
    workspace uuid NOT NULL REFERENCES pilot.workspaces(workspace),
    manifest text NOT NULL,
    base text,
    tip text,
    remote_tip text,
    state text NOT NULL CHECK (state IN ('queued','claiming','recorded','failed','conflict')),
    created timestamptz NOT NULL DEFAULT clock_timestamp(),
    claimed timestamptz,
    summary text NOT NULL,
    changes text
);
CREATE UNIQUE INDEX session_git_writer ON pilot.session_git(workspace) WHERE state IN ('queued','claiming');
CREATE TABLE pilot.session_events (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES pilot.sessions(id),
    created timestamptz NOT NULL DEFAULT clock_timestamp(),
    event text NOT NULL
);
CREATE TABLE pilot.session_usage (
    session_id uuid NOT NULL REFERENCES pilot.sessions(id),
    turn text NOT NULL,
    activity text NOT NULL CHECK (activity IN ('conversation','title')),
    model text NOT NULL,
    effort text,
    input_tokens bigint,
    output_tokens bigint,
    cached_tokens bigint,
    reasoning_tokens bigint,
    total_tokens bigint,
    recorded timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (session_id, turn)
);
CREATE INDEX session_usage_time ON pilot.session_usage(recorded);

-- A policy change cuts off the old owner before the replacement can start.
CREATE FUNCTION pilot.session_revoke() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE pilot.sessions SET state='draining', handle=NULL, reason='policy_changed'
    WHERE context=NEW.name AND state IN ('starting','running');
    RETURN NEW;
END $$;
CREATE TRIGGER session_revoke AFTER UPDATE OF archived,gdpr_strict ON pilot.contexts
    FOR EACH ROW WHEN (NEW.archived OR NEW.gdpr_strict IS DISTINCT FROM OLD.gdpr_strict)
    EXECUTE FUNCTION pilot.session_revoke();

CREATE FUNCTION pilot.close_session_grants() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM pilot.session_tickets WHERE session_id=NEW.id;
    DELETE FROM pilot.session_lookups WHERE session_id=NEW.id;
    UPDATE pilot.session_reviews SET state='expired' WHERE session_id=NEW.id AND state='pending';
    INSERT INTO pilot.session_events(id,session_id,event) VALUES(gen_random_uuid(),NEW.id,NEW.state);
    RETURN NEW;
END $$;
CREATE TRIGGER close_session_grants AFTER UPDATE OF state ON pilot.sessions
    FOR EACH ROW WHEN (NEW.state IN ('draining','closed') AND NEW.state IS DISTINCT FROM OLD.state)
    EXECUTE FUNCTION pilot.close_session_grants();
