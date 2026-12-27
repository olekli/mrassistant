-- Installation policy remains the authority for provisioned session directories,
-- fallback routing and special processors. User settings cannot grant those roles.
ALTER TABLE pilot.contexts
    ADD COLUMN archived boolean NOT NULL DEFAULT false,
    ADD COLUMN managed boolean NOT NULL DEFAULT false,
    ADD COLUMN triage_enabled boolean NOT NULL DEFAULT true;
ALTER TABLE pilot.live
    ADD COLUMN context_settings jsonb,
    ADD COLUMN context_document text,
    ADD COLUMN settings_revision bigint NOT NULL DEFAULT 0,
    ADD COLUMN slack_catalog jsonb;
CREATE TABLE pilot.slack_subscriptions (
    context text REFERENCES pilot.contexts(name) NOT NULL,
    workspace_id text NOT NULL,
    channel_id text NOT NULL,
    PRIMARY KEY (context,workspace_id,channel_id)
);
