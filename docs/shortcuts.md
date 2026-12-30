# Keyboard shortcuts

[Documentation](README.md) · [Reader guide](reader.md) · [Contexts and planning](organizing.md)

These are the default keys for the built-in reader. **Press `?` for help with the current view** and `:` for commands available on the selected row. Use `Tab` to complete a command and `Enter` to run it. Uppercase means Shift. For `Ctrl-w O`, hold Ctrl and press w, release both, then press Shift and o.

## Moving around

| Keys | Action |
| --- | --- |
| `Ctrl-Space` / `Ctrl-t` | Previous / next context |
| `Space c` / `Space m` | Choose a context / mode in its bar. Type a prefix, use `Tab` or `j` and `k`, then `Enter`. |
| `u` / `m` / `t` | Triage / Mail / Task. From Briefing, `t` follows the selected task. |
| `Alt-b` | Open Briefing |
| `j` / `k` | Move down / up. In an expanded reader these scroll the text. |
| `gg` / `G` | First / last |
| `l` / `h` | Open / go back |
| `Enter` / `Esc` | Toggle details / cancel or back out |
| `Ctrl-d` / `Ctrl-u` | Scroll half a page down / up |
| `/` / `//` | Find here / search across contexts. Use arrows and `Enter` in global results. |
| `n` / `N` | Next / previous local match |
| `r` | Refresh the reader |
| `Space u` | Request a context update for pending work. [New instructions](reader.md#give-instructions) already queue an update on save or Apply. |
| `:config` / `:login` / `:sync` | Open settings / sign in again / inspect mail and Todoist sync |
| `:q` | Quit |

If the terminal or operating system captures a key, use the selection bars. You can [change the two context shortcuts](organizing.md#change-the-order-and-keys) in `:config`.

## Triage and Mail

| In Triage | Action |
| --- | --- |
| `A` | Acknowledge without creating work |
| `x` / `X` | Ignore the message / suppress the exact sender |
| `R` | Start a reply task. Type instructions after the command. |
| `:needs-action` | Stage a task, optionally followed by instructions |
| `:assign-task` | Pick an existing task |
| `:wrong-context` / `:add-context` | Move to a context / also file in another |
| `:clear` | Clear the staged choice. Repeating the action also clears it. |
| `:apply` / `W` | Review choices in this context / all contexts. `Enter` applies, `Esc` returns to the queue. |

The [similarity rule](reader.md#handle-similar-mail) has its own save step. In **Mail**, actions can take effect immediately. Check the prompt before confirming.

| In Mail | Action |
| --- | --- |
| `a` / `p` | Switch back to the context’s default view / toggle the task pane |
| `:older` / `:newer` | Page through the context archive |
| `:thread` | Show related messages |
| `H` / `U` / `B` | Switch HTML and text / inspect links / open a browser copy |
| `i` | Edit the selected message’s note |
| `:assign-task` / `:reassign-task` / `:unlink-task` | Add, change or remove a task link |
| `:allow-sender` | Remove a sender rule for future mail |

## Tasks and correspondence

| Keys | Action |
| --- | --- |
| `o` / `:new-task Title` | Start a task |
| `x` | Complete or reopen the selected task. For open subtasks use `Enter` to list, `X` to complete all or `Esc` to cancel |
| `:title` / `:resolve` | Rename a task / [resolve a Todoist conflict](todoist.md#resolve-simultaneous-edits) |
| `i` | Edit the note for the focused task or message |
| `Tab` | Move between the list and Correspondence |
| `:attach` | Add mail or an unassigned draft to the task |
| `:priority P1` | Set priority from P1 (highest) to P4 |
| `:deadline YYYY-MM-DD` / `:schedule YYYY-MM-DD` | Set the due date / planned date. Use `clear` instead of a date to remove it. |
| `:project` / `:unproject` | Choose an existing project / remove the assignment |
| `:subtask Title` / `:parent` / `:unparent` | Add a subtask / choose a parent / detach |
| `:item Text` / `:check` / `:remove-item` | Add, toggle or remove a checklist item |
| `/clarification` | Find tasks marked Needs clarification in Task or Briefing |
| `:accept-suggestion` / `:dismiss` | Review a proposed association or clear the flag. Press Enter to confirm or Esc to cancel. |
| `za` / `zo` / `zc` | Toggle, open or close one fold |
| `zR` / `zM` | Open or close all folds |

With a draft selected in Correspondence, use `:edit-draft`, `:draft-from`, `:draft-cc`, `:send-draft` or `:discard-draft`. The available commands depend on the draft’s state.

## Outbox

| Keys | Action |
| --- | --- |
| `i` / `f` / `c` | Edit the body / choose the sending account / edit Cc |
| `p` / `P` | Greeting and sign-off / recipient relationship and tone |
| `R` | Browse recipient files and review proposals |
| `s` / `d` | Review sending / discarding |
| `y` / `Esc` | Confirm the displayed action / cancel |

## Briefing, Calendar and Ledger

| View | Keys |
| --- | --- |
| Briefing | `:filter all`, `:filter attention` or `:filter` for context choices. `l` opens the task. `Esc` returns from it. |
| Calendar | `←` / `→` move by day, `-` / `+` by week. `T` selects today. `:date YYYY-MM-DD` jumps to a date. |
| Orders | `za` toggles order items. `Tab` focuses mail. `:ack-reminder` acknowledges a return reminder. |
| Invoices | `:filter standalone` finds documents without an order. `Tab` focuses mail. |

Use `Space m` to open any available view. Type `:filter` and press `Enter` to see the choices for that view.

## Workspace and Session

These keys use the normal tmux workspace. With `mrassistant app --standalone` use the reader’s own bars and keys. Inside a session regular typing, including `/`, goes to the provider.

| Keys | Action |
| --- | --- |
| `Ctrl-w ?` / `Ctrl-w g` | Workspace help / choose context or mode |
| `Ctrl-w O` | Open Outbox, including from Session |
| `Alt-h` or `Alt-s` / `Alt-l` | Start or focus Session / focus the reader |
| `Ctrl-w z` / `Ctrl-w o` | Toggle split / switch panes |
| `Ctrl-w S` | Inspect the session, select a provider or handle review requests |
| `Ctrl-w U` | Choose a file on this computer for upload |
| `Space i` / `Ctrl-w P` | Stage a [reference to the selection](reader.md#bring-a-task-into-a-session) / paste it into the attached terminal without submitting |
| `Ctrl-w p` | Create a project from Session |
| `Ctrl-w R` | Reconnect the terminal |
| `Ctrl-w d` | Close the workspace |

Closing the workspace can leave a session running on the server. See [session controls, files and stopping](sessions.md#use-the-session).
