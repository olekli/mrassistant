# Use Todoist from your phone or desktop

Create a task in mrassistant, then use Todoist to reschedule it, change its priority or mark it done while you’re away. The server keeps syncing when you close the reader. Open **Task** or **Briefing** to see the result. Enter `:sync` for the latest pull, last successful write, pending work, held items and any retry time.

## Where the work appears

If the operator enables this option, **all active contexts, including future and strict contexts**, get their own private personal projects. For example, a task in the *Print workshop* project in `studio` appears in the **Print workshop** section of the **studio** project in Todoist. Its subtasks appear underneath it. A task without a project appears outside the sections.

| Action | Where to do it |
| --- | --- |
| Create a task or subtask | Use mrassistant. Start with `:new-task` or `:subtask`. |
| Change title, priority, scheduled date or time, deadline, completion | Use either app. P1 is the highest priority. In Todoist the date is when you plan to do the work. The separate deadline is when it must be done. |
| Assign projects, move subtasks or edit the tree | Use mrassistant. The top-level task determines placement in Todoist. A detached child uses its own project. |
| Review messages, notes and checklists | Use mrassistant. These stay out of Todoist. |

The initial export includes **open tasks**. Previously completed tasks stay local unless reopened. A new task awaiting a match or clarification stays local until that decision is settled. A merged task shares the surviving task's entry. After export, a completed task retains its link.

Tasks show a key such as `PILOT-42` alongside the title. The server uses stored IDs to identify the project, section and task. Copying an entry, typing its key or creating something directly in Todoist never creates work in mrassistant. A Todoist comment never becomes an instruction. Unrelated projects, team workspaces and Inbox are outside the mirror.

## Complete a task

Press `x` to complete or reopen a task. If the task has open descendants, `Enter` shows them, `X` completes the entire branch and `Esc` cancels. This check includes folded and filtered tasks. Completing the last subtask leaves the parent open. Reopening a subtask also reopens its ancestors. Siblings keep their status.

Completing a parent in Todoist can close all its subtasks. If mrassistant has new or moved subtasks that Todoist had not yet seen, the reader keeps that branch open and shows **Needs clarification**. Use `:resolve` and choose **Keep new work open** or inspect the affected tasks and confirm **Complete all** with `X`.

If a new instruction or unfinished checklist item overlaps a completion, you can **Reopen task** or **Keep completed**. Both choices preserve the new information. You can reach these reviews in Briefing even when the task is completed.

## Resolve simultaneous edits

Suppose the deadline was 15 January. You change it to 18 January in Todoist, then to 20 January in mrassistant before synchronization. The reader shows **Synchronization conflict** with all three dates.

1. Select the task in Task or Briefing and use `:resolve`.
2. Use `h` and `l` to switch fields. Choose **Use mrassistant** or **Use Todoist** with `j` and `k`.
3. Press `Enter` to apply or `Esc` to leave the choice pending. If another edit changes the evidence, review the new values.

Different fields can sync independently. A user edit takes precedence over a competing background inference. A deliberate clear counts as an edit. Decisions are checked again against the next pull. The [Todoist API](https://developer.todoist.com/api/v1/) does not provide conditional task writes. If a change arrives during the short interval between a read and a write, it can be overwritten before the server observes it.

## What gets shared

Activation shares context names, project names, task keys, titles, priorities, planned dates and times, supported deadlines, nesting and completion. **Titles and names can contain confidential information.** Strict model routing still applies to model calls. The Todoist export includes strict contexts independently of model routing. Leave the feature disabled if that sharing is inappropriate.

The mirror sends no correspondence, message IDs, attachments, checklists, notes, summaries, model prompts or drafts. An optional managed description adds a single `[mrassistant]` line with the task key and, on accounts without native deadlines, the deadline. The default leaves descriptions alone. Existing user text and labels are preserved.

## When something is waiting

The server normally checks the whole account every 30 seconds. On an idle account the interval increases to one minute, then two. Edits can take another cycle to verify. Opening the reader or changing contexts makes no extra Todoist requests. You can continue working during an outage.

- **Rate limit.** The server honors the provider's retry time across restarts. Without a usable time it waits 15 minutes. Check `:sync` before trying again.
- **Missing, moved, shared or archived.** Restore the original item and private project in Todoist if appropriate. The server holds unsafe changes. It never deletes mirror entries, replaces a missing task by name or sends it to Inbox.
- **Blocked completion or move.** Look for a subtask added directly in Todoist. Move it out of the managed branch if you want to proceed. Its contents are never imported.
- **Capacity.** Check [project limits](https://www.todoist.com/help/account-and-billing/plans/usage-limits-in-todoist-e5rcSY). If the [section limit](https://www.todoist.com/help/todoist/features/introduction-to-sections-rOrK0aEn) is reached, extra projects' tasks appear outside the sections until there is space. Do not delete a populated section to make room.
- **Recurring dates.** The mirror currently handles ordinary tasks. Remove recurrence on a linked task in Todoist to resume synchronization.

## Enable the mirror as the installation operator

Start with the [installation helper](install.md#plan-apply-verify) and a verified [backup](operations.md). Keep a single active installation per account. The account token has broader access than the mirror uses. Treat it as a secret and reserve it for this installation. The deployment mounts the credential in the Todoist adapter only. The state service communicates over a private Unix socket.

1. Use the account’s [API token](https://developer.todoist.com/api/v1/) and expected user ID, the `user.id` from a Sync response. The expected ID protects against a token from a different account. Enter the token at the hidden prompt or supply `--token-file` with an operator-owned file of mode 0600. Keep it out of shell arguments, the reader and Git.

```sh
mra todoist configure --account-id "$TODOIST_USER_ID"
mra check
mra plan
```

2. Review and apply the plan. This stages access to `api.todoist.com`. The first deployment leaves export off. Preview the export without making any Todoist changes.

```sh
mra apply --plan "$PLAN"
mra verify
mra todoist preview
```

3. Check every context, task count, strict setting, capacity, same-name warning and project binding. No existing project will be adopted. Resolve warnings before continuing. Only use `preview --descriptions` at first setup if you explicitly want the managed line. The selected description policy is retained on resume.

4. If the scope is correct and `ready` is true, use the returned `approval` value within 30 minutes. A change to the export requires a fresh preview.

```sh
mra todoist enable --accept "$APPROVAL"
mra todoist status
```

5. Wait for project creation, section creation and nested tasks to settle. Check for pending work, warnings, reviews and unconfirmed operations. Take another backup to preserve the bindings and command journal.

### Pause and recover

Run `mra todoist pause` to stop account traffic. It preserves bindings and queued changes. To resume, review a fresh preview and enable it. If the credential or endpoint addresses change, configure the same account again and review and apply the updated deployment. Keep the previous account ID.

The server uses one incremental cursor and one dispatcher. A batch contains at most 100 commands. The account budget allows 120 attempts in 15 minutes, including at most eight full reads. The adapter verifies private destinations before dispatch. Submitted command IDs and receipts survive restarts. A lost response is retried using the same operation ID and payload. The worker stops replay after 13 days.

For a stale cursor the worker automatically takes a fresh baseline. To request a comparison manually while enabled, use `mra todoist rebaseline`. This pull can incorporate changes locally and sends no writes. A later regular cycle can send changes. Absence from the active list alone never establishes completion.

Use `mra todoist retry` with the operation UUID from status only after fixing a definite rejection. Ambiguous writes require checking the original object and receipt. Preserve the journal. Restoring an older backup can lose recent bindings. Keep the mirror paused until you have reconciled work since that backup and confirmed there is no second writer.
