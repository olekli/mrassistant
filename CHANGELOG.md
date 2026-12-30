# Release notes

## Unreleased

- With background processing enabled, applying instructions in Triage or saving a task or message note queues an immediate update. The worker can use [original excerpts](docs/models.md#task-instructions) from primary mail, extra IMAP accounts and Slack. Ask explicitly to add subtasks or checklist items.
- New **Needs action** decisions can use relevant PDF and text excerpts to match existing work. Review disputed links and proposed subtasks under [Needs clarification](docs/reader.md#review-related-work).
- The optional [Todoist mirror](docs/todoist.md) creates private context projects and sections. Edit titles, priority, dates and completion from either app. Conflicts and unconfirmed work stay visible in Task and Briefing. Parent completion now checks the entire branch even when synchronization is off.
- These updates require schema 33. [Back up and upgrade](docs/operations.md#upgrade-and-rollback) the state service and worker together. Use a matching reader to review suggestions. Existing tasks are left alone. Earlier Slack and extra IMAP notes stay local until you edit them.
- The desktop keeps your login when it cannot connect to the issuer. A reader timeout or closing a pane lets an in-progress renewal finish without replaying the action. `mrassistant auth status` shows the 30-day login deadline.
- [Illustrated reader guide](docs/reader.md), [keyboard shortcuts](docs/shortcuts.md) and [documentation index](docs/README.md) with separate paths for desktop users and operators.

## 0.2.0-rc.1

Experimental source preview for one owner on one Linux node. [Build the reader and server from source](docs/build.md#build-from-source). Read [measurements and limitations](docs/tested.md) before choosing a placement.

- Native terminal reader on Linux or macOS with context switching, Triage, Mail, tasks, Outbox, Briefing, ledgers and calendar. The default Cargo build includes the reader.
- Browser login, single-owner consent, OS credential storage and HTTPS and WebSocket connections for reader, terminal and file traffic.
- A shared installer for local Linux, a separate Linux server or a compatible operator-managed cluster. Bundled identity, inspection, explicit plans, retained storage and encrypted recovery.
- Previewed primary inbox import, manual filing and persistent local decisions. IMAP write-back and confirmed SMTP are individual opt-ins. Extra mail, calendars, Slack, Fetchmail monitoring and model processing need explicit configuration.
- Optional per-context Codex and Vibe terminals, file transfers and private Git synchronization. Hold session launches until provider and workspace setup have been verified.

### Compatibility

Keep reader and operator on this same version. The inventory includes schema 30, state protocol 7, gateway protocol 1 and PostgreSQL 16. Synthetic upgrade fixtures exercised schemas 28 and 29. A fresh installation starts with an empty database. Older installations with different credentials, storage layouts or no operator journal need a separate migration review.

Use [backup, upgrade and rollback](docs/operations.md). A newer schema can prevent an in-place rollback. Keep the prior verified artifacts and a restorable backup. Rehearsal keys are for tests only. An official release requires a separate signing key. This preview includes no binaries or prebuilt images.
