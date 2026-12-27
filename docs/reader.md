# A first pass through the reader

Start with `mrassistant app`. The top bar lists contexts. `M` counts messages awaiting triage and `T` counts open tasks. The footer selects a view. Startup opens the first context with a triage queue or **Briefing** when every queue is empty.

## Learn six moves

| Keys | Result |
| --- | --- |
| `Ctrl-Space` / `Ctrl-t` | Previous / next context |
| `Space c` / `Space m` | Select a context / mode in its bar. Type a prefix, use `Tab` to complete or `j` and `k` to cycle. `Enter` accepts. |
| `j` / `k`, `l` / `h`, `Esc` | Move down / up, open / return, cancel |
| `/` / `//` | Find in the current selection / search across contexts. `n` and `N` move between matches. Session handles its own slash commands. |
| `:`, `Tab`, `?` | Show valid commands, complete a command, open searchable help |
| `:q` / `Ctrl-w d` | Quit the reader / leave the workspace |

Uppercase means Shift. `Ctrl-w U` means Ctrl and w together, then uppercase U. If your terminal or OS intercepts a key, use the selection bars. In `:config` edit the context order, previous and next bindings and confirmation for similar mail. Set `EDITOR` to a trusted local editor that waits until the document closes.

## Make your first task

With an empty installation choose `misc`, then **Task**. Type `:new-task Check a sample receipt`, set `:priority P2` and `:deadline YYYY-MM-DD` using an actual date. Add a note with `:note Verify the total` and a checklist entry with `:item File a copy`. Use `:subtask` for a nested task. Use `x` to complete or reopen. This works without an AI account. Use `Alt-b` for **Briefing**, ordered across contexts by deadline and priority. It includes the overdue, today and tomorrow sections even when empty. Use `:filter attention` or `:filter all`.

## Review a message

Once a [mailbox](accounts.md) is active, use `u` for **Triage**. It contains unread, unassigned work in the selected context. Mail already linked to a task, confirmed sent copies and mail handled by a specialized ledger stay accessible in **Mail**. A note you send yourself can still need review. Mail history is scoped to the current context. Use `:older` and `:newer` to page through it.

1. Select the first message marked `N`. Choose `A` to acknowledge, `x` to ignore this message or `X` for its exact sender. To create a task, type `:needs-action Verify the paperwork` or `:needs-reply Confirm Friday afternoon`. In the automatic drafting configuration a reply note can produce a draft. No message is sent by this choice.
2. The row stays in the queue. `✓` means staged and `~` marks a suggestion. The reader advances and shows the choice and note alongside the message. Return to replace a choice or repeat it to clear it. `:wrong-context` moves a misfiled message, `:add-context` deliberately adds another context, and `:assign-task` attaches it to existing work. Omit a name to use the picker.
3. Review with `:apply` for this context or `W` for all contexts, then `Enter`. Check suggested choices too. `Esc` cancels review. This is the point at which the server applies the decisions. Writes back to the mailbox require the operator's separate opt-in.
4. Open **Task** with `t` or the mode picker. Use `Tab` to move to correspondence and `l` to open a message. The list includes linked incoming and outgoing messages and associated drafts. Use `:deadline clear` to remove a deadline. An action without a date normally gets a deadline three days after the message date.

In **Mail**, `H` toggles HTML and text, `U` searches for links and `B` opens a browser copy when available. External links can reveal information to their destination. `:sync` explains the status in the footer. A scan is a local archive check. It cannot certify that remote intake succeeded.

## Review a draft

Open **Outbox** from the mode bar or with `Ctrl-w O`. Review the actual text and headers. `i` edits the body in your local editor. `f` selects the sending account and `c` edits Cc. `p` records a salutation and sign-off and `P` opens relationship notes. Use `R` to review proposed updates. Notes are shared across sending accounts for the same recipient and context. Only an explicit save makes them preferences.

When a sender has been enabled, `s` opens the send review. Check From, To, Cc and any always-Bcc recipient. `y` confirms the displayed message. `d` instead starts a discard review. If delivery is uncertain, check the sending account before taking any further action. A lost final receipt can mean the remote server already accepted the message.

## Optional views

- **Session** opens inside its own context. `Alt-h` starts or focuses it and `Alt-l` returns. `Ctrl-w z` toggles the split. `Ctrl-w S` opens controls and `Ctrl-w U` selects local files. Read [session limits](sessions.md) before uploading. Session availability depends on enrollment, login and context policy.
- **Calendar** shows configured appointments and planned work. Use the arrow keys to select a day and `T` for today. Source calendars are read-only.
- **Ledger** is available for contexts with a ledger. Orders collect purchases, deliveries and returns. Invoices include standalone receipts. Check the original correspondence before relying on an extracted amount or return date.
- **Configuration** is reached through `:config`. Add a context under Contexts, then open its description in the editor. Configure the [account references](accounts.md) separately from the credentials held by the operator.
