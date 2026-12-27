-- Interactive leases are renewed by the manager. Neither age nor detachment
-- alone is a reason to interrupt a healthy session.
ALTER TABLE pilot.sessions
    ALTER COLUMN expires SET DEFAULT clock_timestamp()+interval '2 minutes',
    ADD COLUMN observer uuid,
    ADD COLUMN activity_stream uuid,
    ADD COLUMN activity_seq bigint,
    ADD COLUMN activity_revision bigint,
    ADD COLUMN activity_at timestamptz,
    ADD COLUMN activity text NOT NULL DEFAULT 'unknown'
        CHECK (activity IN ('working','waiting','idle','unknown')),
    ADD COLUMN idle_since timestamptz,
    ADD COLUMN idle_key uuid;
UPDATE pilot.sessions SET expires=least(expires,clock_timestamp()+interval '2 minutes')
    WHERE state IN ('starting','running');
CREATE TABLE pilot.session_demand (
    context text PRIMARY KEY REFERENCES pilot.workspaces(context),
    generation uuid NOT NULL,
    expires timestamptz NOT NULL
);
CREATE VIEW pilot.session_activity AS
SELECT s.id,
       CASE WHEN s.state='running' AND s.activity_at>now()-interval '25 seconds'
            THEN s.activity ELSE 'unknown' END AS model,
       CASE WHEN s.state='running' AND s.activity='idle' AND s.activity_at>now()-interval '25 seconds'
            AND s.handle IS NULL AND s.detached IS NOT NULL AND s.idle_since IS NOT NULL
            THEN greatest(s.idle_since,s.detached) END AS idle_start
FROM pilot.sessions s;

-- A row exists only after the explicit switch to the multi-workspace service.
-- Its settings are installation policy. They are never supplied by a reader.
CREATE TABLE pilot.workspace_installation (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision bigint NOT NULL DEFAULT 1,
    paused boolean NOT NULL,
    automatic boolean NOT NULL,
    legacy text[] NOT NULL,
    prepare text[] NOT NULL,
    disabled text[] NOT NULL,
    owner text,
    last_pressure_stop timestamptz
);
CREATE TABLE pilot.workspace_intents (
    workspace uuid PRIMARY KEY REFERENCES pilot.workspaces(workspace),
    desired text NOT NULL CHECK (desired IN ('active','disabled','archived','staged')),
    revision bigint NOT NULL DEFAULT 1,
    template integer NOT NULL DEFAULT 1,
    completed bigint NOT NULL DEFAULT 0,
    registered bigint NOT NULL DEFAULT 0,
    transferred bigint NOT NULL DEFAULT 0,
    phase text NOT NULL DEFAULT 'preparing' CHECK (phase IN
        ('preparing','registering','ready','failed','blocked','archived','disabled','staged')),
    last_checked timestamptz,
    problem text,
    retries integer NOT NULL DEFAULT 0,
    retry_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    attempt uuid,
    deadline timestamptz,
    CHECK ((attempt IS NULL) = (deadline IS NULL)),
    CHECK (greatest(completed, registered, transferred)<=revision)
);
CREATE TABLE pilot.workspace_resources (
    workspace uuid NOT NULL REFERENCES pilot.workspace_intents(workspace),
    resource text NOT NULL,
    identity uuid NOT NULL UNIQUE,
    volume text UNIQUE,
    PRIMARY KEY(workspace,resource)
);
CREATE TABLE pilot.workspace_writers (
    writer text PRIMARY KEY,
    public_key text UNIQUE,
    deploy_id bigint UNIQUE CHECK (deploy_id>0),
    checked_at timestamptz,
    checking uuid,
    workspace uuid UNIQUE REFERENCES pilot.workspace_intents(workspace),
    repository text UNIQUE,
    repository_id bigint UNIQUE CHECK (repository_id>0),
    setup_key uuid UNIQUE,
    state text NOT NULL DEFAULT 'spare' CHECK (state IN ('spare','reserved','verifying','ready','blocked')),
    attempt uuid,
    deadline timestamptz,
    retry_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    retries integer NOT NULL DEFAULT 0,
    CHECK ((attempt IS NULL) = (deadline IS NULL)),
    CHECK ((state='spare') = (workspace IS NULL)),
    CHECK (state NOT IN ('ready','verifying') OR (repository_id IS NOT NULL AND public_key IS NOT NULL AND deploy_id IS NOT NULL))
);
CREATE TABLE pilot.session_providers (
    provider text PRIMARY KEY CHECK (provider IN ('codex','vibe')),
    status text NOT NULL,
    checked timestamptz NOT NULL DEFAULT clock_timestamp()
);
ALTER TABLE pilot.session_reviews ADD COLUMN receipt uuid, ADD COLUMN git_verified timestamptz;
ALTER TABLE pilot.session_git ADD COLUMN receipt uuid;

CREATE FUNCTION pilot.workspace_catalog_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE pilot.workspace_installation SET revision=revision+1;
    UPDATE pilot.changes SET generation=generation+1;
    RETURN NULL;
END $$;
CREATE TRIGGER workspace_catalog_insert AFTER INSERT ON pilot.workspace_intents
    FOR EACH ROW EXECUTE FUNCTION pilot.workspace_catalog_change();
CREATE TRIGGER workspace_catalog_update AFTER UPDATE ON pilot.workspace_intents
    FOR EACH ROW WHEN ((OLD.revision,OLD.phase,OLD.problem,OLD.transferred) IS DISTINCT FROM
        (NEW.revision,NEW.phase,NEW.problem,NEW.transferred))
    EXECUTE FUNCTION pilot.workspace_catalog_change();
CREATE TRIGGER workspace_catalog_route AFTER UPDATE ON pilot.workspaces
    FOR EACH ROW WHEN ((OLD.route,OLD.providers,OLD.generation,OLD.repository) IS DISTINCT FROM
        (NEW.route,NEW.providers,NEW.generation,NEW.repository))
    EXECUTE FUNCTION pilot.workspace_catalog_change();
CREATE TRIGGER workspace_catalog_git AFTER UPDATE ON pilot.workspace_writers
    FOR EACH ROW WHEN (OLD.state IS DISTINCT FROM NEW.state)
    EXECUTE FUNCTION pilot.workspace_catalog_change();

-- Block new authorization immediately. Already claimed effects are reconciled
-- under the original generation before a replacement generation may open.
CREATE FUNCTION pilot.workspace_revoke() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT FROM pilot.workspace_installation) THEN RETURN NEW; END IF;
    UPDATE pilot.workspaces SET route='disabled',changed_at=clock_timestamp()
        WHERE context=NEW.name;
    UPDATE pilot.workspace_intents i SET
        revision=revision+1,attempt=NULL,deadline=NULL,retries=0,retry_at=clock_timestamp(),
        desired=CASE WHEN NEW.archived THEN 'archived' ELSE 'disabled' END,
        phase=CASE WHEN phase='blocked' THEN 'blocked' WHEN NEW.archived THEN 'archived' ELSE 'disabled' END
        FROM pilot.workspaces w WHERE w.context=NEW.name AND i.workspace=w.workspace;
    DELETE FROM pilot.session_demand WHERE context=NEW.name;
    RETURN NEW;
END $$;
CREATE TRIGGER workspace_revoke AFTER UPDATE OF archived,gdpr_strict ON pilot.contexts
    FOR EACH ROW WHEN (NEW.archived IS DISTINCT FROM OLD.archived OR NEW.gdpr_strict IS DISTINCT FROM OLD.gdpr_strict)
    EXECUTE FUNCTION pilot.workspace_revoke();
