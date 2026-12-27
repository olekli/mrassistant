-- Briefing is a view. Retain the old context as a historical reference,
-- without routing new mail or scheduling work in it.
UPDATE pilot.contexts SET archived=true, triage_enabled=false, requested_at=NULL
WHERE name='briefing';

-- Only change the generated preamble. Never rewrite a user's descriptions.
WITH header AS (
    SELECT E'# Contexts appear in section order. Remove to archive, re-add the same ID to restore.\n# Changes to the header require reopening the workspace.' AS prefix
)
UPDATE pilot.live
SET context_document=overlay(context_document placing '' from length(prefix)+1 for length(' Briefing is fixed.')),
    settings_revision=settings_revision+1
FROM header WHERE starts_with(context_document, prefix || E' Briefing is fixed.\n');

-- Keep mail tagged solely with the retired ID searchable without giving
-- another context's session access to it. Normal archives stay hidden.
CREATE OR REPLACE VIEW pilot.readable_messages AS
SELECT m.* FROM pilot.messages m
WHERE m.disposition IS DISTINCT FROM 'ignore-sender'
  AND (m.contexts = ARRAY['briefing']
       OR EXISTS (SELECT FROM pilot.contexts c WHERE c.name=ANY(m.contexts) AND NOT c.archived))
  AND NOT EXISTS (SELECT FROM pilot.slack_threads sl WHERE sl.message_id=m.id AND sl.posts='[]');
