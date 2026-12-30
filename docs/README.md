# mrassistant documentation

[Project overview](../README.md) · [Reader guide](reader.md) · [Keyboard shortcuts](shortcuts.md) · [Troubleshooting](troubleshooting.md)

## Use the app

| I want to… | Start here |
| --- | --- |
| Connect a Linux or macOS computer to an installation | [Install the reader, trust the server and sign in](desktop.md) |
| Try a task before connecting a mailbox | [Create a task and find it in Briefing](reader.md#try-a-task-first) |
| Decide which messages need work | [Triage a conversation](reader.md#triage-a-conversation) |
| Check a reply, choose an account or edit recipient notes | [Review a draft](reader.md#review-a-draft) |
| Locate an old message or a task in another context | [Search the reader](reader.md#find-it-again) |
| Add a context or change the order and shortcuts | [Set up your contexts](organizing.md) |
| Review deadlines, appointments, purchases and receipts | [Briefing, Calendar and the ledgers](organizing.md#choose-what-to-work-on) |
| Understand which work the AI can do automatically | [Background AI](../README.md#what-the-ai-does-in-the-background) and [what data it uses](models.md#know-what-will-be-processed) |
| Work with Codex or Mistral Vibe | [Bring a task into a session](reader.md#bring-a-task-into-a-session) and [transfer files](desktop.md#file-transfers) |

## Install mrassistant

The **reader** runs in your terminal. The **server** stores your mail, tasks and workspaces on one Linux node. Even on a single workstation, the server runs in Kubernetes. You can operate both parts yourself. A reader connecting to an existing installation needs only private HTTPS access and a browser for sign-in.

| Where the server runs | Where you use the reader | Installation path |
| --- | --- | --- |
| On the same Linux workstation | That workstation | [Local Linux](local-linux.md) |
| On a separate Linux machine | Linux or macOS on your private network | [Client and server](server.md) |
| On one selected Linux node in an existing cluster | Linux or macOS over private HTTPS | [Existing Kubernetes](existing.md) |

Try the first installation with disposable storage and test accounts. The operator controls the server, its credentials and its backups. The single owner login grants access to all contexts and approvals.

1. Read [how the components fit together](architecture.md) and [what has been tested](tested.md). Check the requirements in your chosen installation path. For a new node, follow [K3s prerequisites and setup](k3s.md).
2. Choose [bundled login or a compatible external issuer](identity.md), then [build the server images and sign the local inventory](build.md#build-from-source). Keep the reader and server on the same revision.
3. [Install and verify](install.md). Inspect the target, run the isolation probe, review the plan and verify the private route.
4. [Connect the desktop](desktop.md). Make a task in the empty installation. On a disposable lab, try the [six-message practice inbox](sample-inbox.md). It occupies the primary mailbox slot. Use a fresh installation for personal mail.
5. [Back up and rehearse recovery](operations.md) before relying on the installation. Keep a verified encrypted copy away from the node and store the decryption identity separately.

## Connect services

Start with only the features you need. The operator supplies endpoints and secrets. The reader’s `:config` menu handles account references, subscriptions and context descriptions. Keep credentials out of the editor.

- [Mail, Slack and calendars](accounts.md) covers the primary inbox preview, optional IMAP read flags, approved SMTP delivery, additional inboxes, Slack channels and DMs, CalDAV and Fetchmail monitoring.
- [Todoist](todoist.md) covers the optional task mirror, phone edits, completion, review and operator setup.
- [Background processing](models.md) covers automatic filing, summaries, drafting, similarity suggestions, Email Me task capture and spending limits.
- [Context sessions](sessions.md) covers provider enrollment, workspace isolation, file reviews, capacity and optional private Git repositories. Session subscriptions and background API usage are configured separately.

## Maintain or contribute

- [Operations and recovery](operations.md) and [troubleshooting](troubleshooting.md)
- [Security policy](../SECURITY.md), [release notes](../CHANGELOG.md) and [release rehearsal](rehearsal.md)
- [Contributor checks](../CONTRIBUTING.md), [license](../LICENSE), [notice](../NOTICE) and [third-party components](../THIRD_PARTY.md)
