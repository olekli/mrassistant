-- Enrollment runs under a launch hold. No running lease can be created
-- until the operator verifies the enabled owners, identities and claims.
ALTER TABLE pilot.workspace_installation
    ADD COLUMN launch_hold boolean NOT NULL DEFAULT false,
    ADD COLUMN providers text[] NOT NULL DEFAULT ARRAY['codex','vibe']
        CHECK (providers <@ ARRAY['codex','vibe'] AND array_position(providers,NULL) IS NULL);
