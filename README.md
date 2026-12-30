# mrassistant

mrassistant is a keyboard-driven terminal app for turning email and Slack conversations into tasks. Each task keeps the original conversation, your notes and any draft reply together.

Keep work and home in separate **contexts**, each with its own inbox, tasks and instructions. One **Briefing** shows what’s due across all of them.

With [background AI](#what-the-ai-does-in-the-background) enabled, **Mistral** can file incoming mail by context, summarise threads and draft replies from your instructions. You can also [start an AI session](#start-an-ai-session) with **Mistral Vibe** or **OpenAI Codex** to work through a task alongside the reader.

**Experimental source preview · 0.2.0-rc.1**

This version supports one owner and one Linux server node. [Build from source](docs/build.md#build-from-source) to try it. No prebuilt clients or server images are provided.

[Reader guide](docs/reader.md) · [Keyboard shortcuts](docs/shortcuts.md) · [Deployment](#deployment) · [Installation](docs/README.md#install-mrassistant) · [All documentation](docs/README.md)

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

Select the room booking and press `l` to open its task. Press `Esc` to return to the same spot in Briefing.

Use [Todoist](docs/todoist.md) on your phone to reschedule work or mark it done. Each context gets a private project. When you change the same deadline in both apps before they sync, the reader lets you choose which date to keep.

Planning the week? Check your [calendar appointments](docs/organizing.md#check-the-week). Looking for a conversation? Use `/` to search the current view or `//` to [search across contexts](docs/reader.md#find-it-again).

## What the AI does in the background

[Background processing](docs/models.md) runs on the server, even when the reader is closed. It uses the Mistral API, with usage limits and billing separate from interactive sessions. You can enable either feature independently.

| When | What happens |
| --- | --- |
| New mail arrives | Sender rules and known threads take precedence. For unassigned mail, the AI uses your context descriptions to choose one destination. Unmatched mail goes to `misc`. |
| A conversation develops | Short summaries highlight requests in individual messages and what’s still open in the thread. |
| You add instructions to **Needs reply** | For mail in your primary inbox, the AI uses the original email, your instructions and any recipient preferences to prepare an editable draft in Outbox after you apply the choice. |
| You apply **Needs action** to unlinked mail | The AI checks [related work](docs/reader.md#review-related-work) in the same context and can read relevant attachment excerpts. Clear continuations join the existing task. Conflicting evidence and possible subtasks appear in **Task** and **Briefing** for your review. |
| You apply instructions or save a note | The AI uses your instructions and the original correspondence to [update the task](docs/reader.md#give-instructions) right away. It can revise the description, priority and dates, select an existing project and add subtasks or checklist items when you ask. Your manual settings take precedence. |
| A purchase or receipt arrives | The AI extracts details such as delivery status, return deadlines and amounts for the [order](docs/organizing.md#follow-an-order) and [invoice](docs/organizing.md#find-a-receipt-without-an-order) ledgers. |

Two features have their own opt-in settings.

- [Ignore similar](docs/reader.md#handle-similar-mail) flags messages that resemble your example from the same sender. You can change the suggested action in Triage.
- [Email Me task capture](docs/models.md#optional-email-me-task-capture) turns qualifying voice transcriptions into tasks automatically, skipping Triage.

## Start an AI session

With the room booking open, press `Alt-h` to start or focus a session in `studio`. Use `Ctrl-w z` to see the task and the session side by side. Try asking the assistant to check the draft before you send it.

> Read Maya’s original email on PILOT-42 and compare it with my draft. Have I answered all her questions? What do I still need to do before noon?

The assistant can look up messages and tasks in the selected context, work with its files and prepare a revised draft. Press `Alt-l` to return to the reader or `Ctrl-w O` to review the reply in Outbox. You decide whether to send it.

Use `Ctrl-w S` to choose an available provider or stop the session. Within a context, **Mistral Vibe** and **OpenAI Codex** share the same files and keep separate conversation histories. Switching providers stops the current session, so save your work first.

See [session setup](docs/sessions.md#enroll-one-or-both-providers) to enable either or both providers. The [reader guide](docs/reader.md#bring-a-task-into-a-session) shows how to share a task reference or upload a file.

## Deployment

The **reader** and your editor run on your Linux or macOS computer. You sign in through a browser. The reader connects to a private gateway over HTTPS and secure WebSockets. You can use the app without an SSH account or Kubernetes credentials.

The **Kubernetes cluster** runs the server on one Linux node. Shared services sync mail, store messages and tasks in PostgreSQL and run optional background processing. They keep working when you close the reader, as long as the server stays awake.

**Each context runs its AI session in a separate Kubernetes Pod.** Starting a session in `studio` launches a Pod in that context’s namespace. Its tools can access the studio’s mail and tasks. A session in `home` gets its own Pod and workspace. Files and conversation histories persist when you stop a session.

For a new installation, the guides use K3s to run Kubernetes on a single machine.

| Where to run the server | What that means for you |
| --- | --- |
| [K3s on your Linux workstation](docs/local-linux.md) | Run the reader and server on one computer. Background work pauses when it sleeps. |
| [K3s on a separate Linux server](docs/server.md) | Keep sync running while your laptop is off. Connect over a private network or VPN. |
| [An existing Kubernetes cluster](docs/existing.md) | Use one compatible Linux node and the cluster’s storage and networking. |

See the [architecture and data flows](docs/architecture.md) for what stays on the desktop, what the cluster stores and what providers can receive. [Session Pods have internet access](docs/sessions.md#access-and-boundaries).

## Get started

The screenshots show the built-in reader with fictional data and optional integrations. You can [try a task](docs/reader.md#try-a-task-first) before connecting a mailbox and use Triage and Task without an AI account.

**Already have a server?** Follow [desktop setup](docs/desktop.md) for Linux or macOS. Use the same source revision as your server. Once you’ve installed the prerequisites and trusted the server certificate, run these commands from the checkout with your own server address.

```sh
cargo install --locked --path . --bin mrassistant
mrassistant login https://assistant.test
mrassistant app
```

**Setting up your own installation?** Choose a [deployment](#deployment), then follow the [installation guide](docs/README.md#install-mrassistant). Start with the [six-message practice inbox](docs/sample-inbox.md) on a separate, disposable installation.

[Release notes](CHANGELOG.md) · [Tested platforms and limits](docs/tested.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [Apache-2.0](LICENSE) · [Notice](NOTICE) · [Third-party components](THIRD_PARTY.md)
