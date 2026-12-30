# Contexts, planning and ledgers

[Documentation](README.md) · [Reader guide](reader.md) · [Keyboard shortcuts](shortcuts.md)

Use a **context** for an area of responsibility, a **project** for related work in that context and a **task** for something you can finish. In the example, `studio` is a context, *Print workshop* is a project and *Confirm the River Room* is a task. **Briefing** lets you see work from every context without moving any of it.

## Set up your contexts

A fresh installation has three [starter contexts](../examples/pilot/default-contexts.toml). Unmatched mail lands in `misc`. The `orders` and `invoices` contexts have ledgers and skip Triage. You can still browse their Mail. The studio and home in the screenshots are examples of contexts you can add.

1. Open `:config` → **Contexts** → **Add New Context**. Enter a short name such as `studio`. Start with a lowercase letter and use up to 32 lowercase letters, digits, hyphens or underscores. The name `briefing` is reserved.
2. Choose the new entry under **Contexts** to edit its Markdown description. The editor runs on your computer. Set `$EDITOR` to an editor that waits until you close the file.
3. Describe what belongs here and name a few borderline cases. Save and close the editor. Open the context again to check the saved description.

For a print studio, you could write the following.

> File workshop bookings, participant questions, print proofs and exhibition planning here. Put supply orders and parcel updates in orders. Put standalone receipts in invoices.

When [automatic filing](models.md) is enabled, the classifier uses these descriptions for new mail. A known thread can determine the destination first. Automatic filing selects one context. You can still use `:add-context` explicitly where policy allows. In manual mode move unmatched messages from `misc` with `:wrong-context`.

### Change the order and keys

Choose `:config` → **Navigation**. This file belongs to this computer. For example, to put the two busiest contexts first and switch with the arrow keys while holding Ctrl, use

```yaml
context_order: [studio, home]
previous_context: Ctrl-Left
next_context: Ctrl-Right
confirm_ignore_similar: true
```

Unlisted contexts follow in server order. Use `context_order: []` to restore server order. Reopen the workspace if prompted. The default keys are `Ctrl-Space` and `Ctrl-t`. Leave confirmation on if you want to review the sharing of excerpts before saving a [similarity example](reader.md#handle-similar-mail).

When switching contexts the reader first checks for pending triage. If there is none, it returns to the view you last used there during this run. On a first visit it checks for pending outgoing mail, then opens Task. Use `Space m` to choose another view, including Ledger.

### Choose accounts

**Mail Accounts**, **Slack Channels** and **Calendars** in `:config` each open a YAML file with commented examples. The operator sets up the credentials separately. Use the [account guide](accounts.md) for credential references, inbox subscriptions, default senders, Always BCC, Slack conversations and calendar collections. Never paste passwords or tokens into these files.

## Group related work

Select a task and type `:project` to choose an existing project in the same context. Use `:unproject` to take it out. If you have an enabled Session, `Ctrl-w p` opens the project creation prompt from that session.

| When you need… | Use |
| --- | --- |
| A step with its own deadline, priority and status | `:subtask Choose two paper colours` |
| To place an existing task under another | `:parent` to choose a parent, `:unparent` to detach |
| A small step within the current task | `:item Check head count`, then `:check 1` to tick or untick it |
| A reminder on the task itself | `:note Bring the paper samples` |
| The instructions that went with a particular message | `Tab` into Correspondence, select the message and press `i` |

Press `za` to fold or unfold a project or parent task. Press `zR` to expand everything. A subtask is a task in its own right and appears independently in Briefing. A checklist item stays on its task.

Press `x` to complete or reopen a task. With open subtasks, press `Enter` to show them, `X` to complete the whole branch or `Esc` to cancel. Reopening a child also reopens its ancestors. You can rename a task with `:title`. If [Todoist](todoist.md) is enabled, `:resolve` opens pending synchronization decisions.

## Choose what to work on

Open **Briefing** with `Alt-b`. The default `:filter all` includes all open tasks. The sections are **Overdue**, **Due today**, **Due tomorrow**, **Later** and **No deadline**. Empty sections say *No tasks*. When two tasks have the same deadline, P1 comes before P2, P3 and P4.

![Briefing selects the studio booking due today. Other sections include a late library renewal, tomorrow’s return, later work and an undated task.](screenshots/briefing.png)

The **deadline** is when the work is due. The **scheduled date** is when you plan to do it. For the print workshop you might use `:schedule 2026-10-15` and `:deadline 2026-10-16` for the handouts. The task stays under Friday’s deadline even though you plan to do the work on Thursday. Use `:schedule clear` or `:deadline clear` to remove one date.

- `:filter attention` narrows the list to work flagged for attention, including overdue, imminent and high-priority work.
- `:filter studio` limits the list to one context. Use `:filter` for a picker.
- Press `l` to open a task in its own context. Press `Esc` from the task list to return to the same place in Briefing.

## Check the week

Choose **Calendar** with `Space m`. Browse a seven-day view of [connected calendars](accounts.md#optional-additional-sources). Press `j` or `k` to select an appointment and inspect the time, calendar and location. The sources are read-only. Setting a task’s scheduled date does not book a calendar event.

![A week of studio and home appointments. Friday’s workshop runs from 14:00 to 17:00 in the River Room.](screenshots/calendar.png)

Move by day with `←` and `→`, by week with `-` and `+`, or jump back to today with `T`. Use `:date 2026-10-16` for a particular day. Type `:filter` to select a calendar or context and `:filter all` to see them together again.

## Follow an order

Choose `orders` with `Space c`, then **Ledger** with `Space m`. A row collects purchase details and related correspondence. You can check an order without creating a task for every shipping notice.

![The selected ink roller has a registered return. The order details, three supporting messages and the seller’s return instructions appear together.](screenshots/orders.png)

1. Use `:filter attention` to see orders needing review. Try `:filter delivery`, `:filter returnable`, `:filter returns` or `:filter refunds` for a specific question. Use `:filter orders` to return to the purchase list.
2. Press `za` to inspect individual items and `Tab` to move into the supporting messages. Check the original seller’s instructions before relying on an extracted date. A `~` before a return date means it is an estimate.
3. Use `:filter unmatched` to find messages without a purchase. Select an eligible message and use `:link-order` to choose the right order. On linked mail, `:reassign-order` and `:unlink-order` correct the association.

Use `:ack-reminder` to dismiss a return reminder. You still need to arrange the return with the seller.

## Find a receipt without an order

Switch to `invoices` and choose **Ledger**. Use `:filter standalone` for documents such as a room hire receipt. Use `:filter with-order` for documents tied to purchases. You can also choose `:filter invoices`, `:filter receipts` or `:filter all`.

![The invoice ledger shows a standalone room hire receipt alongside a framing invoice linked to an order. The selected receipt’s source email names its PDF.](screenshots/invoices.png)

Check issuer, reference, amount and payment status against the source in **Correspondence**. A missing amount is unknown. A document can appear here even if its message is filed in another context. Use [global search](reader.md#find-it-again) if you remember only a merchant name or order number.
