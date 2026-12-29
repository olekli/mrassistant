# A first pass through the reader

[Documentation](README.md) · [Keyboard shortcuts](shortcuts.md) · [Contexts and planning](organizing.md)

Once you’ve [connected your desktop](desktop.md), run `mrassistant app`. The top bar answers **where am I working?** The bottom bar answers **what am I looking at?** You can switch from Triage to Mail or Task without leaving your current context.

In the examples, `studio 6M 3T` means six messages in Triage and three open tasks. The `M` count includes staged messages until you apply your choices. The screenshots use a fictional print studio, simulated services and the built-in reader without session panes. A new installation starts empty.

| To get around | Keys |
| --- | --- |
| Choose a context or view | `Space c` or `Space m`, then type a prefix and press `Enter`. `Tab` completes it. |
| Move down or up | `j` or `k` |
| Open, go back or cancel | `l`, `h` or `Esc` |
| See commands for this selection | Type `:` and press `Tab` to complete a command. |
| Look up a key | Press `?`, then `/` to search the help screen. |
| Quit | Type `:q` and press `Enter`. Review staged decisions first if you want to keep them. |

## Try a task first

No mailbox or model account is required. With nothing to triage, the app opens in **Briefing**. Use `Space c` to choose `misc`, then `Space m` to choose **Task**. Type each command in the reader and press `Enter`.

1. `:new-task Check the room booking` creates a task. Select it with `j` or `k` if needed.
2. `:priority P2` sets its priority. Use `:deadline 2026-10-15` with a date of your choice.
3. `:note Ask about equipment` adds a task note. `:item Check head count` adds one checklist item. Toggle that item with `:check 1`.
4. Press `Alt-b` to find the task in Briefing. Press `l` on its row to open it in its own context. `Esc` takes you back.

When you finish, use `x` on the task row. It leaves Briefing. You can reopen it with `x` in Task. **The same key ignores a message in Triage.** Check the highlighted row and the shortcut bar before acting.

## Triage a conversation

With a [connected inbox](accounts.md), startup opens the first context in header order that has work to review. Press `u` to return to Triage. Messages appear oldest first, with the cursor on the first undecided row.

Triage is for unread messages that still need a decision. Replies already linked to a task appear in its correspondence. Messages handled by a ledger go there directly. You can still find both in **Mail**.

![Studio triage with a room request selected. Ack, Action and Reply are staged. The three N rows are still undecided.](screenshots/triage.png)

Read the original message below the list. At least 108 terminal columns give the decision its own pane on the right when there is enough height. In a narrower window the reader shows a staged choice above the message.

| What the message needs | What to do in Triage |
| --- | --- |
| Nothing further | `A` acknowledges it. It remains available as correspondence. |
| A reply | Press `R`, type your instructions and press `Enter`. You can also type `:needs-reply` followed by a space and your instructions. |
| Work other than a reply | `:needs-action Pick two paper colours by 2026-10-16` creates a task with that deadline when applied. |
| An existing task | `:assign-task` opens a searchable picker. Linking a thread can bring in other messages too. |
| A different context | `:wrong-context` moves it for review. `:add-context` also keeps the current assignment. Omit the name to choose from a list. |
| No further consideration | `x` ignores this message across contexts. `X` suppresses past and future mail from the exact From address. |

For a new `:needs-action` task the default deadline is **three calendar days after the message date**. Use an explicit date after `by` or write `no deadline` to override it. A reply task has no such default. You can [change either date](organizing.md#choose-what-to-work-on) later.

### Review before applying

A choice advances the cursor and leaves the row in place. `N` means the row needs a decision. A check mark and a label such as `[Reply]` show a choice. A tilde in the label marks a suggestion. Move back with `k` and pick another action to replace the choice. Repeat the same action or use `:clear` to clear it.

- Use `:apply` to review this context, or `W` to review choices across all contexts. **Suggestions count too.** Press `Esc` to revise the batch.
- Press `Enter` on the review screen to apply. Unchosen rows stay in Triage. If the batch stops partway through, check the confirmed count and review the remaining choices.
- The reader advances to the next context with pending messages. When all queues are clear, it opens Briefing. Applying a batch never sends a reply.

Decisions persist in mrassistant. Changing the primary inbox’s read flags requires [separate opt-in](accounts.md#read-flags). Additional inboxes and Slack are read-only. A reply task for those sources reminds you to answer in the original app.

### Handle similar mail

With [embeddings enabled](models.md#stage-similarity-separately), `:ignore-similar` saves an example from an eligible sender. **Saving the example is separate from applying the queue.** It can share excerpts of this message and eligible unread mail from that sender with Mistral. The example defaults to Acknowledge and matches default to Ignore. They stay visible for review and you can override each one.

Use `:unignore-similar` on a flagged message to remove the sender’s examples and flags. For a blanket sender rule created with `X`, use `:allow-sender` in Mail. Lifting that rule allows future messages through. It does not restore previously ignored content.

## Work from the task

Choose **Task** in the message’s context with `t`. You can also open a task directly from Briefing or global search.

![The selected room booking has a deadline, a checklist and a message note on the left. The unsent reply is open on the right.](screenshots/task.png)

Press `Tab` to focus **Correspondence**. Use `j` and `k` to compare incoming messages, your linked replies and unsent drafts. Press `l` to expand a message. Use `Esc` to back out and `Tab` to return to the task. The reader remembers your selected message for each task.

- Press `i` on the task to edit its note. With an incoming message selected, `i` edits the note attached to that message. Your instructions stay separate from the sender’s words.
- Use `:attach` on a task to find mail or an unassigned draft. On a linked message, use `:reassign-task` or `:unlink-task` to correct a link. A reply draft follows its original message.
- Add a checklist item for a small step. Use `:subtask Print the handouts` when the step needs its own status, priority or deadline. See [projects and subtasks](organizing.md#group-related-work).

### Review related work

Applying `:needs-action` to an unlinked message creates a task straight away. With [background processing](models.md#task-instructions) enabled, the worker checks for related work in the same context, even without a note. A clear continuation moves its correspondence and notes to the existing task and updates that task’s description. The temporary row disappears. Your manual settings take precedence and the three-day default deadline does not transfer. Independent work stays separate. If you already know the destination, use `:assign-task` directly.

If the evidence contradicts your note, the reader keeps the requested action and shows **Needs clarification**. For example, you might ask to check a bill for room hire, while the attached invoice lists equipment hire. The reader shows the discrepancy and, when possible, a suggested destination. Distinct steps within existing work appear as suggested subtasks.

Search for `/clarification` in Task or Briefing, or use `:filter attention` in Briefing. Read the reason and proposed destination. Use `:accept-suggestion` and confirm to make the current task a child or to move its correspondence and notes into the indicated task. A confirmed merge keeps the destination’s description and dates. Use `:dismiss` to clear the flag and keep both tasks unchanged. When a suggestion becomes stale, you can still link the message manually.

### Give instructions

With [background task updates](models.md#task-instructions) enabled, applying **Needs action** or **Needs reply** with instructions queues an update immediately. Saving a task note or editing a linked message note does the same. Keep working while the model reads the original correspondence and updates the description. Your task title and manual settings stay intact.

| What you want | What to type |
| --- | --- |
| Create a task with a priority and deadline | `:needs-action Prepare the workshop by 2027-01-15. P2` |
| Give each step its own task | `:note Create subtasks for booking the room and ordering paper` |
| Keep small steps on the current task | `:message-note Checklist: collect keys, test projector` |

Ask for subtasks or a checklist explicitly in English or German. The worker can append up to 12 entries of each requested kind. Existing items keep their completion state, and the same title with different capitalization or spacing counts as a duplicate.

## Review a draft

A `:needs-reply` choice with instructions on primary mail can request a draft when [background drafting](models.md) is active. An optional [session](sessions.md#use-the-session) can also prepare one. Check the original message and verify names, dates, amounts and promises yourself.

![Outbox shows one draft and two sent messages. The selected reply to Maya is marked Draft · not sent and linked to task PILOT-42.](screenshots/outbox.png)

1. Choose **Outbox** with `Space m`, or press `Ctrl-w O` in the workspace. Drafts and recent delivery records share the list.
2. Press `i` to edit the body in your local `$EDITOR`. Use `f` to choose From and `c` to edit Cc. A single exact match to your addresses in the original To or Cc takes precedence over a context default. Otherwise you may need to choose a sender.
3. With [outbound mail configured](accounts.md#optional-outbound-mail), press `s` to review sending. Check **From, To, Cc, any Always BCC address, subject and body**. Press `y` only when you want to send this version. `Esc` cancels. Use `d` for a separate discard review.
4. If you see **Delivery uncertain**, check the sending account before retrying. The server may have accepted the email even though its final acknowledgement was lost. Follow [delivery recovery](troubleshooting.md#delivery-recovery).

For future drafts, `p` sets greeting and sign-off preferences. `P` opens Markdown notes about the relationship and tone for this recipient in this context, shared across sending accounts. Use `R` to browse recipient files and review proposed edits. Saving notes and sending a message require separate decisions.

## Bring a task into a session

If your operator has enabled [Codex or Mistral Vibe](sessions.md#use-the-session), you can keep a task open while you discuss it. Use the normal `mrassistant app` workspace. Check the context first. Its session has access to that context’s tools and files.

1. Press `Alt-h` to start or focus the session. Use `Ctrl-w z` to toggle the split and `Alt-l` to focus the reader.
2. Select **Confirm the River Room** in Task and press `Space i`. This stages a short reference with the task key, title, priority, status and dates. The original mail and your instructions stay out of the pasted text.
3. When you see the provider’s input line, press `Ctrl-w P` to paste. Add a request such as *Read Maya’s original email and compare it with the draft. Which questions have I left unanswered?* Review the prompt before submitting it.
4. Press `Ctrl-w O` to check a draft in Outbox. Use `Ctrl-w S` for session status, provider choice, pending reviews and stopping. Returning to the reader can leave the session running.

For a local file, press `Ctrl-w U`. Type part of its name, use completion and check the destination context before approving the upload. The [file transfer guide](desktop.md#file-transfers) explains where downloads land and how to verify receipt. Only share material you are comfortable disclosing to the selected provider.

## Find it again

Press `m` for **Mail**, the history of the selected context. An unread message can appear here without needing triage. It might already be linked to a task, belong to a ledger or fall outside the initial review period. Use `:thread` to see related messages, `:older` and `:newer` to page through history.

- `/room` searches the current view. In the Mail list it searches that context’s archive. Inside an expanded message it searches the text.
- `//room` searches across contexts. It can find tasks, appointments, orders, financial documents, mail and Slack conversations. Archive matches can arrive after the other results.
- Choose a result with the arrow keys and press `Enter`, or press `Esc` to stay where you were. In Session, slash commands belong to the provider. Press `Alt-l` to return to the reader first.

![Global search for room finds the booking task, two appointments and three messages. The selected task will open in studio.](screenshots/search.png)

For HTML email use `H` to switch between text and rendered HTML, `U` to inspect links and `B` to open a local browser copy when available. Following a link contacts its destination.

If something looks missing, check the footer. **Sync** is the age of the last successful primary IMAP pull. **Scan** describes only a local archive check. Use `:sync` to inspect failed or late checks, skipped messages, optional Fetchmail monitoring and pending flag changes. See [mail troubleshooting](troubleshooting.md#mail-tasks-and-effects).
