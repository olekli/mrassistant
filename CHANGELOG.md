# Release notes

## Unreleased

- [Illustrated reader guide](docs/reader.md), [keyboard shortcuts](docs/shortcuts.md) and [documentation index](docs/README.md) with separate paths for desktop users and operators.

## 0.2.0-rc.1

Private source candidate for evaluation on one Linux node. Read [measurements and limitations](docs/tested.md) before choosing a placement.

- Native terminal reader on Linux or macOS with context switching, Triage, Mail, tasks, Outbox, Briefing, ledgers and calendar. The default Cargo build includes the reader.
- Browser login, single-owner consent, OS credential storage and HTTPS and WebSocket connections for reader, terminal and file traffic.
- A shared installer for local Linux, a separate Linux server or a compatible operator-managed cluster. Bundled identity, inspection, explicit plans, retained storage and encrypted recovery.
- Previewed primary inbox import, manual filing and persistent local decisions. IMAP write-back and confirmed SMTP are individual opt-ins. Extra mail, calendars, Slack, Fetchmail monitoring and model processing need explicit configuration.
- Optional per-context Codex and Vibe terminals, file transfers and private Git synchronization. Hold session launches until provider and workspace setup have been verified.

### Compatibility

Keep reader and operator on this same version. The inventory includes schema 30, state protocol 7, gateway protocol 1 and PostgreSQL 16. Synthetic upgrade fixtures exercised schemas 28 and 29. A fresh public installation starts with an empty database. Older installations with different credentials, storage layouts or no operator journal need a separate migration review.

Use [backup, upgrade and rollback](docs/operations.md). A newer schema can prevent an in-place rollback. Keep the prior verified artifacts and a restorable backup. The private rehearsal key must be replaced for any public release. No public binary distribution is part of this candidate.
