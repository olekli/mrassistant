# mrassistant

mrassistant is a keyboard-driven terminal app for turning email and Slack conversations into tasks. Read a message, decide what it needs and move on. When you return to the task, the original conversation, your notes and any draft reply are together.

Keep work and home in separate **contexts**, each with its own inbox, tasks and instructions. One **Briefing** shows what’s due across all of them.

[Reader guide](docs/reader.md) · [Keyboard shortcuts](docs/shortcuts.md) · [Installation](docs/README.md#install-mrassistant) · [All documentation](docs/README.md)

## Work through your inbox

**Triage** opens on the first message that needs a decision. Acknowledge it, ignore it, link it to an existing task or create a new one. Each choice stays visible while you move down the list.

![Triage in the studio context. Three messages have decisions and three still need one. Maya’s email is on the left and the instructions for a reply are on the right.](docs/screenshots/triage.png)

Maya can hold a room until noon. To stage the reply shown above, press `R` on her undecided message, type `Confirm 14:00 for twelve. Request a drying rack.` and press `Enter`. The reader advances. Press `k` to go back and change your choice.

When you’re ready, press `W` to review choices across all contexts and `Enter` to apply them.

## Pick up where you left off

Applying **Needs reply** creates a task. Give it a deadline, put it in a project or break it into subtasks and checklist items. Press `Tab` to move between the task and its correspondence.

![The Print workshop project, a task to confirm the River Room, its checklist and three linked messages. The selected reply is still a draft.](docs/screenshots/task.png)

With [automatic drafting](docs/models.md) enabled, your instructions can produce an editable reply. Open **Outbox** to check the sender, recipients and wording. **Sending requires a separate confirmation for each message.**

## See what’s due across contexts

Switch contexts with `Ctrl-Space` and `Ctrl-t`, or press `Alt-b` for **Briefing**. It groups open tasks by deadline and orders them by priority within each date. When there’s nothing to triage, the app opens here.

![Briefing across studio, home, orders and invoices. The room confirmation is due today, ahead of tomorrow’s return and printing tasks.](docs/screenshots/briefing.png)

Select the room booking and press `l` to go straight to its task. Press `Esc` to return to the same spot in Briefing.

## What else can I do?

- **Find a conversation.** Open Mail for the current context. Use `/` to search here or `//` to [search across contexts](docs/reader.md#find-it-again).
- **Plan your week.** Check [calendar appointments](docs/organizing.md#check-the-week) alongside the dates you set for your tasks.
- **Track purchases and receipts.** Follow [deliveries and returns](docs/organizing.md#follow-an-order) or find [invoices and receipts](docs/organizing.md#find-a-receipt-without-an-order) alongside the original messages.
- **Automate routine work.** [Optional background processing](docs/models.md) can file mail, summarise threads and turn [Email Me transcriptions](docs/models.md#optional-email-me-task-capture) into tasks.
- **Work with an assistant.** Open a [Codex or Mistral Vibe session](docs/reader.md#bring-a-task-into-a-session) in the selected context to inspect correspondence, work with files or prepare a draft.

The screenshots show the built-in reader with fictional data and optional integrations. You can triage mail and manage tasks without an AI account.

## Get started

**0.2.0-rc.1 is a single-owner release candidate.** Start with a disposable installation and a test mailbox. You can [try a task](docs/reader.md#try-a-task-first) before enabling mail, sending, models or sessions.

**Already have a server?** Follow [desktop setup](docs/desktop.md) for Linux or macOS. From a verified checkout with the prerequisites installed and the server certificate trusted, replace the example address with your private server’s origin.

```sh
cargo install --locked --path . --bin mrassistant
mrassistant login https://assistant.test
mrassistant app
```

**Setting up your own installation?** Choose [local Linux with K3s](docs/local-linux.md), [a separate Linux server](docs/server.md) or [an existing Kubernetes cluster](docs/existing.md). The [installation guide](docs/README.md#install-mrassistant) covers the common steps and a [six-message practice inbox](docs/sample-inbox.md). Review [where your data goes](docs/architecture.md) before connecting personal accounts.

[Release notes](CHANGELOG.md) · [Tested platforms and limits](docs/tested.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [Apache-2.0](LICENSE) · [Notice](NOTICE) · [Third-party components](THIRD_PARTY.md)
