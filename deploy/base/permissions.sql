-- Run as the schema owner after a successful migration. The long-lived
-- server can read migration state and provider placeholders but cannot
-- replace installation checksums, populate an outbox or alter the schema.
BEGIN;
REVOKE ALL ON ALL TABLES IN SCHEMA pilot FROM pilot_runtime;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA pilot FROM pilot_runtime;
GRANT SELECT ON ALL TABLES IN SCHEMA pilot TO pilot_runtime;
GRANT USAGE ON SEQUENCE pilot.issues_number_seq TO pilot_runtime;
GRANT UPDATE ON pilot.changes TO pilot_runtime;
GRANT INSERT ON pilot.register, pilot.order_reminder_receipts TO pilot_runtime;
GRANT INSERT,UPDATE ON pilot.commands, pilot.instructions, pilot.issues, pilot.live, pilot.drafts, pilot.model_calls,
    pilot.messages, pilot.threads, pilot.sources, pilot.work_failures, pilot.order_schedule
    TO pilot_runtime;
GRANT INSERT,UPDATE,DELETE ON pilot.contexts, pilot.projects, pilot.ignored_senders,
    pilot.thread_summaries, pilot.flag_queue, pilot.order_links, pilot.order_evidence,
    pilot.task_windows, pilot.appointments, pilot.calendars, pilot.contact_preferences, pilot.recipient_notes TO pilot_runtime;
GRANT INSERT,UPDATE ON pilot.slack_threads, pilot.account_messages, pilot.account_inboxes TO pilot_runtime;
GRANT INSERT,UPDATE,DELETE ON pilot.slack_subscriptions TO pilot_runtime;
GRANT EXECUTE ON FUNCTION pilot.mail_work(boolean) TO pilot_runtime;
GRANT INSERT,UPDATE ON pilot.workspaces, pilot.sessions, pilot.session_git TO pilot_runtime;
GRANT INSERT,UPDATE,DELETE ON pilot.session_tickets, pilot.session_lookups, pilot.session_reviews,
    pilot.session_receipts, pilot.session_events TO pilot_runtime;
GRANT INSERT ON pilot.session_usage TO pilot_runtime;
GRANT INSERT,UPDATE ON pilot.workspace_installation, pilot.workspace_intents, pilot.workspace_resources,
    pilot.workspace_writers, pilot.session_providers TO pilot_runtime;
GRANT INSERT,UPDATE,DELETE ON pilot.session_demand TO pilot_runtime;
GRANT UPDATE ON pilot.todoist_account TO pilot_runtime;
GRANT INSERT,UPDATE ON pilot.todoist_links, pilot.todoist_writes, pilot.todoist_reviews TO pilot_runtime;
COMMIT;
