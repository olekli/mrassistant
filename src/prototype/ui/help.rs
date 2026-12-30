//! The same shortcut reference drives both keymaps, local search and narrow panes.
use super::*;

struct Guide {
    width: usize,
    lines: Vec<Line<'static>>,
}

impl Guide {
    fn new(width: u16) -> Self {
        Self {
            width: usize::from(width).min(120),
            lines: Vec::new(),
        }
    }

    fn heading(&mut self, title: &str) {
        if !self.lines.is_empty() {
            self.lines.push(Line::default());
        }
        let mut line = Line::from(title.to_owned().fg(theme::LABEL).bold());
        if self.width > line.width() + 4 {
            line.push_span("  ");
            line.push_span("─".repeat(self.width - line.width()).fg(theme::RULE));
        }
        self.lines.push(line);
    }

    fn note(&mut self, text: &str) {
        self.lines.push(text.to_owned().fg(theme::QUIET).into());
    }

    // One entry per cell. Keep a section in one column if pairing its
    // entries would wrap a description underneath the opposite shortcut.
    fn rows(&mut self, entries: &[(&str, &str)]) {
        let longest = entries
            .iter()
            .map(|(key, _)| key.width())
            .max()
            .unwrap_or(0);
        let label = longest + 1;
        let paired = entries.len() > 1
            && entries
                .iter()
                .all(|(_, desc)| label + desc.width() + 2 <= self.width / 2);
        for row in entries.chunks(if paired { 2 } else { 1 }) {
            let mut line = Line::default();
            for &(key, desc) in row {
                if line.width() > 0 {
                    line.push_span(" ".repeat(self.width / 2 - line.width()));
                }
                if key.starts_with(':') {
                    let (name, args) = key.split_at(key.find(' ').unwrap_or(key.len()));
                    line.push_span(name.to_owned().fg(theme::REQUEST).bold());
                    if !args.is_empty() {
                        line.push_span(args.to_owned().fg(theme::WHEN));
                    }
                } else {
                    line.push_span(key.to_owned().fg(theme::KEY).bold());
                }
                // On narrow panes spend space on the explanation first.
                let spaces = if label + desc.width() <= self.width {
                    label - key.width()
                } else {
                    1
                };
                line.push_span(" ".repeat(spaces));
                line.push_span(desc.to_owned());
            }
            self.lines.push(line);
        }
    }

    fn drafts(&mut self) {
        self.heading("Outbox");
        self.rows(&[
            ("i", "Edit body"),
            ("f", "Choose From"),
            ("c", "Edit Cc"),
            ("p", "Contact preferences for future drafts"),
            ("P", "Recipient relationship and tone"),
            ("R", "Recipient files and pending suggestions"),
            ("s", "Review sending"),
            ("d", "Review discarding"),
        ]);
        self.rows(&[
            ("y", "Confirm on the review screen"),
            ("Esc", "Cancel review"),
        ]);
        self.note("If delivery is uncertain, check the sending account before trying again.");
    }
}

pub(super) fn outbox(width: u16) -> Vec<Line<'static>> {
    let mut guide = Guide::new(width);
    guide.drafts();
    guide.heading("Navigation");
    guide.rows(&[
        ("j/k", "Next or previous message"),
        ("gg/G", "First or last message"),
        ("l", "Open message"),
        ("Enter", "Toggle full view"),
        ("h", "Back"),
        ("r", "Refresh"),
        ("PgUp/Dn", "Scroll"),
        ("Ctrl-u/d", "Scroll half a page"),
        ("/", "Find in list or message"),
        ("n/N", "Next or previous match"),
    ]);
    guide.lines
}

impl App {
    pub(super) fn help(&mut self) {
        self.preview = Some(Preview::Help {
            previous_scroll: self.scroll,
        });
        self.preview_motion.clear_detail();
        self.scroll = 0;
    }

    pub(super) fn help_lines(&self, width: u16) -> Vec<Line<'static>> {
        let mut guide = Guide::new(width);
        let title = if self.vim {
            "Vim reader shortcuts"
        } else {
            "Reader shortcuts"
        };
        let mut line = Line::from(title.fg(theme::MARK).bold());
        if guide.width >= 60 {
            line.push_span("     ");
            line.push_span("Key".fg(theme::KEY).bold());
            line.push_span("   ");
            line.push_span(":command".fg(theme::REQUEST).bold());
            line.push_span(" argument".fg(theme::WHEN));
        }
        guide.lines.push(line);

        // Start with the visible view. The rest remains available via /,
        // even when a command is unavailable for the selected message.
        self.view_help(&mut guide, self.mode);
        self.navigation_help(&mut guide);
        for mode in [
            Mode::Triage,
            Mode::Mail,
            Mode::Task,
            Mode::Outbox,
            Mode::Briefing,
            Mode::Calendar,
            Mode::Ledger,
        ] {
            if mode != self.mode && (self.policy().has(mode.label()) || mode == Mode::Ledger) {
                self.view_help(&mut guide, mode);
            }
        }
        guide.heading("Settings and updates");
        guide.rows(&[
            (
                ":config",
                "Edit shortcuts, context order and similarity confirmation in $EDITOR",
            ),
            (
                "Space u",
                if self.state.page.is_some() {
                    "Process pending notes in this context"
                } else {
                    "Preview a context update"
                },
            ),
        ]);
        if self.can_configure() {
            guide.note("Mail Accounts includes Always BCC. Use :config for Slack Channels, Calendars and Contexts.");
            guide.note("Additional accounts and Slack are read-only. Reviews stay in mrassistant.");
        }
        if self.login.is_some() {
            guide.rows(&[(
                ":login",
                "Sign in again in your browser and keep staged choices",
            )]);
        }
        if self.state.slack_preview {
            guide.note("Local preview with synthetic email and Slack. No sending or sync. Use --config to save source changes.");
        }
        if self.has_exports() {
            guide.rows(&[(
                ":exports",
                "Review files from Codex before publishing to all clients",
            )]);
        }
        if self.has_sync_details() {
            guide.rows(&[(
                ":sync",
                "Check Fetchmail, IMAP sync, the local archive scan and read/unread changes",
            )]);
            guide.note("Sync shows the age of the last successful IMAP pull. Scan means only the local archive check is known. ! indicates a failure, delay or lost connection.");
            guide.note(
                "! Fetchmail flags a failed or overdue source poll, or an unavailable monitor.",
            );
        }
        if self.reader != Reader::Builtin {
            guide.rows(&[("F4", "Compare NeoMutt and the built-in reader")]);
        }
        guide.lines
    }

    fn navigation_help(&self, guide: &mut Guide) {
        let (previous, next) = self.preferences.context_keys();
        let session = self.workspace && self.policy().has("Session");
        guide.heading("Contexts and views");
        guide.rows(&[
            (previous, "Previous context"),
            (next, "Next context"),
            ("Space c", "Choose context"),
            ("Space m", "Choose mode"),
            ("u", "Triage"),
            ("m", "Mail"),
            ("t", "Task"),
            ("Alt-b", "Briefing"),
        ]);
        if self.workspace {
            guide.rows(&[
                ("Ctrl-w g", "Go to a context or mode"),
                ("Ctrl-w O", "Open Outbox"),
            ]);
        }
        guide.note("Type a prefix in the bar. Tab completes, j/k cycles and Enter selects.");
        guide.note("The header shows triage messages (M) and open tasks (T).");

        guide.heading("Navigation and search");
        guide.rows(&[
            ("j/k", "Move down or up"),
            ("Enter", "Toggle expanded view"),
            ("PgUp/Dn", "Scroll"),
            ("Esc", "Go back or clear search"),
            ("/", "Find here, including in Help"),
            ("//", "Global search"),
            ("n/N", "Next or previous match"),
            ("r", "Refresh"),
            ("? or Space ?", "Show shortcuts"),
            (if self.vim { ":q" } else { "q" }, "Quit"),
        ]);
        if self.vim {
            guide.rows(&[
                ("l", "Open or enter linked mail"),
                ("h or q", "Go back"),
                ("J/K", "Next or previous item"),
                ("gg/G", "First or last"),
                ("Ctrl-d/u", "Half page down or up"),
                ("5j", "Move down five rows"),
            ]);
        }
        guide.heading("Commands");
        guide.rows(&[
            (":", "List commands for the selection"),
            ("Tab", "Complete or cycle"),
            ("Ctrl-u", "Clear input"),
            ("Esc", "Cancel"),
        ]);
        guide.note("Use a space before an argument. Brackets mark optional text.");
        guide.note("Leave out a task or context name to choose it from a list.");

        // Use the command editor's actual list, including any restrictions on
        // this message, instead of guessing which actions are available.
        let actions = self.completions();
        guide.heading("Available for this selection");
        let mut commands = Line::default();
        for action in &actions {
            if commands.width() > 0 {
                if commands.width() + action.width() + 3 > guide.width {
                    guide.lines.push(std::mem::take(&mut commands));
                } else {
                    commands.push_span("  ");
                }
            }
            commands.push_span(format!(":{action}").fg(theme::REQUEST).bold());
        }
        guide.lines.push(commands);
        if actions.contains(&"ignore-similar") {
            guide.rows(&[(
                ":ignore-similar",
                "Suggest Acknowledge here and Ignore for similar mail",
            )]);
            guide.note(if self.preferences.confirm_ignore_similar {
                "Confirm before saving the example. Change confirm_ignore_similar in Configuration → Navigation."
            } else {
                "Saves immediately and sends excerpts to Mistral. Enable confirm_ignore_similar in Configuration → Navigation to ask first."
            });
        } else if actions.contains(&"unignore-similar") {
            guide.rows(&[(
                ":unignore-similar",
                "Remove examples and flags for this sender",
            )]);
        }

        if self.workspace {
            guide.heading("Workspace");
            guide.rows(&[
                ("Ctrl-w ?", "Workspace help"),
                ("Ctrl-w d", "Exit workspace"),
            ]);
            if super::workspaces::can_upload(self) {
                guide.rows(&[("Ctrl-w U", "Upload local files to this context")]);
            }
        }
        if session {
            guide.rows(&[
                ("Alt-h / Alt-s", "Start or focus Session"),
                ("Alt-l", "Return to reader"),
                ("Ctrl-w o", "Switch panes"),
                ("Ctrl-w z", "Toggle split or full screen"),
                ("Space s", "Toggle split from reader"),
                (
                    if self.vim { "Space i" } else { "i" },
                    if self.pod_session() {
                        "Stage selection for Session"
                    } else if self.vibe() {
                        "Stage selection for Vibe"
                    } else {
                        "Paste without sending"
                    },
                ),
            ]);
            if self.state.page.is_some() {
                guide.rows(&[("Ctrl-w p", "Create a project from Session")]);
            }
            if self.pod_session() {
                guide.rows(&[
                    ("Ctrl-w S", "Session status, provider and review requests"),
                    (
                        "Ctrl-w P",
                        "Paste into the attached terminal without sending",
                    ),
                    ("Ctrl-w R", "Reconnect the terminal"),
                ]);
            } else if self.vibe() {
                guide.rows(&[
                    ("Ctrl-w P", "Paste into Vibe without sending"),
                    ("Ctrl-w R", "Reconnect Vibe"),
                ]);
            }
        }
    }

    fn view_help(&self, guide: &mut Guide, mode: Mode) {
        let live = self.state.page.is_some();
        let edit = if self.vim { "i" } else { "e" };
        match mode {
            Mode::Triage => {
                guide.heading("Triage");
                guide.rows(&[
                    ("A", "Acknowledge"),
                    ("x", "Ignore message"),
                    ("X", "Ignore sender"),
                    ("W", "Review all contexts, then Enter to apply"),
                    (":apply", "Review only the current context"),
                ]);
                if self.vim {
                    guide.rows(&[("R", "Start a reply task"), ("i", "Edit message note")]);
                }
                guide
                    .lines
                    .push(theme::hints("N needs a choice   ✓ staged   ~ suggested"));
                guide.note("Repeat an action to clear it. A different action replaces it.");
                guide.note("Reviews include suggestions. Esc returns without applying.");
                if self.state.slack_preview {
                    guide.note("One choice covers the displayed thread. Separate posts have their own rows.");
                }
                guide.rows(&[
                    (":needs-reply [note]", "Create a reply task"),
                    (":needs-action [note]", "Start or match an action task"),
                    (":assign-task [task]", "Link a task"),
                    (":add-context [name]", "Add a context"),
                    (":wrong-context [name]", "Move to another context"),
                    (":clear", "Remove this choice"),
                ]);
            }
            Mode::Mail => {
                guide.heading("Mail");
                guide.rows(&[
                    (
                        "a",
                        if self.default_view() == Mode::Ledger {
                            "Toggle Ledger and Mail"
                        } else {
                            "Toggle Triage and Mail"
                        },
                    ),
                    ("p", "Toggle task pane"),
                    ("t", "Open linked task"),
                    (edit, "Edit message note"),
                    (":assign-task [task]", "Link a task"),
                    (":reassign-task [task]", "Change the linked task"),
                    (":unlink-task", "Remove task link"),
                    (":message-note [text]", "Set message note"),
                ]);
                if live && !self.state.slack_preview {
                    guide.rows(&[
                        (":older", "Older mail in this context"),
                        (":newer", "Newer mail in this context"),
                        (":thread", "Show thread"),
                        (":allow-sender", "Remove a sender rule"),
                        ("H", "Toggle HTML and text"),
                        ("B", "Open browser copy"),
                        ("U", "Search links"),
                    ]);
                }
            }
            Mode::Outbox => guide.drafts(),
            Mode::Task => {
                guide.heading("Task");
                guide.rows(&[
                    ("Tab", "Switch tasks and messages"),
                    ("x", "Complete or reopen"),
                    (edit, "Edit task or message note"),
                    (
                        ":attach",
                        if live {
                            "Add mail or an unsent draft"
                        } else {
                            "Add correspondence"
                        },
                    ),
                ]);
                if self.state.slack_preview {
                    return;
                }
                if self.vim {
                    guide.rows(&[
                        ("o", "New task"),
                        ("za", "Toggle fold"),
                        ("zo/zc", "Open or close"),
                        ("zR/zM", "Open or close all"),
                    ]);
                }
                guide.rows(&[
                    (":new-task title", "Create a task"),
                    (":title text", "Rename selected task"),
                    (":note [text]", "Set task note"),
                    (":project [name]", "Choose project"),
                    (":unproject", "Remove from project"),
                    (":priority P1–P4", "Set priority"),
                    (":deadline YYYY-MM-DD", "Set deadline"),
                    (":schedule YYYY-MM-DD", "Set scheduled date"),
                    (":subtask title", "Add subtask"),
                    (":parent [task]", "Choose parent"),
                    (":unparent", "Detach from parent"),
                    (":item text", "Add checklist item"),
                    (":check", "Toggle checklist item"),
                    (":remove-item", "Remove checklist item"),
                ]);
                guide.note("Use clear to remove a date. A schedule can include time and zone, e.g. 2027-01-15T10:30 Europe/Berlin.");
                if live {
                    guide.heading("Task drafts");
                    guide.rows(&[
                        (":edit-draft", "Edit body"),
                        (":draft-from", "Choose From"),
                        (":draft-cc", "Edit Cc"),
                        (":send-draft", "Review sending"),
                        (":discard-draft", "Review discarding"),
                        (":retry-draft", "Retry drafting"),
                        (":reassign-task", "Move a new draft to another task"),
                        (":unlink-task", "Keep a new draft only in Outbox"),
                    ]);
                    guide.note("Replies follow the task of their source message.");
                } else {
                    guide.rows(&[
                        (":window", "Availability"),
                        (":block", "Reserve time"),
                        (":calendar", "Next block"),
                    ]);
                }
            }
            Mode::Briefing => {
                guide.heading("Briefing");
                guide.rows(&[
                    ("l or t", "Open task"),
                    ("Esc", "Return from task"),
                    ("x", "Complete task"),
                    (":filter all", "Show all tasks"),
                    (":filter attention", "Only tasks needing attention"),
                    (":filter name", "Limit to a context"),
                ]);
            }
            Mode::Calendar => {
                guide.heading("Calendar");
                guide.rows(&[
                    ("←/→", "Previous or next day"),
                    ("-/+", "Previous or next week"),
                    ("T", "Today"),
                    (":date YYYY-MM-DD", "Go to date"),
                    (":filter", "Choose calendar or context"),
                ]);
                if live {
                    guide.rows(&[(":refresh", "Read standalone appointments from iCloud")]);
                } else {
                    guide.rows(&[
                        (":move-block", "Move reservation"),
                        (":remove-block", "Remove reservation"),
                        (":filter windows", "Toggle scheduling windows"),
                    ]);
                }
            }
            Mode::Ledger => {
                if self.policy().ledger.is_none() {
                    let mut first = true;
                    for policy in &self.state.policies {
                        let description = match policy.ledger.as_deref() {
                            Some("invoices") => "Invoices and receipts",
                            Some("orders") => "Orders and returns",
                            _ => continue,
                        };
                        if first {
                            guide.heading("Ledger");
                            first = false;
                        }
                        guide.rows(&[(
                            &format!("Space c  {}  →  Space m  Ledger", clean(&policy.name)),
                            description,
                        )]);
                    }
                    return;
                }
                guide.heading("Ledger");
                guide.rows(&[
                    ("Tab", "Switch to linked mail"),
                    (":filter", "Choose filter"),
                ]);
                if self.finance_context() {
                    guide.note(&self.ledger_filters().join("   "));
                } else {
                    guide.rows(&[
                        (if self.vim { "za" } else { "z" }, "Toggle order items"),
                        (":ack-reminder", "Acknowledge reminder"),
                        (":link-order", "Link to order"),
                        (":reassign-order", "Change order"),
                        (":unlink-order", "Remove order link"),
                    ]);
                    if !live {
                        guide.rows(&[(":invoice", "View invoice")]);
                    }
                }
            }
        }
        // Show the shared review commands once, beside the active view.
        let review_view = if self.mode == Mode::Briefing {
            Mode::Briefing
        } else {
            Mode::Task
        };
        if live && !self.state.slack_preview && mode == review_view {
            guide.heading("Task and Briefing · Completion and sync");
            guide.rows(&[
                ("x", "Complete a task or review open subtasks"),
                ("Enter / X / Esc", "Show subtasks, complete all or cancel"),
                (":resolve", "Review a Todoist conflict or new work"),
                ("h/l · j/k", "Switch fields and select a resolution"),
                (":sync", "Check Todoist and mail synchronization"),
            ]);
            guide.heading("Needs clarification · Task and Briefing");
            guide.rows(&[
                (":accept-suggestion", "Review a merge or subtask"),
                (":dismiss", "Clear the flag and keep the task"),
                ("Enter / Esc", "Confirm or cancel"),
            ]);
            guide.note(
                "Find flagged tasks with /clarification. The attention filter includes them.",
            );
            guide.note("If no match is suggested, review the evidence in Task and dismiss the flag when settled.");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::super::display_tests::{reader, render_size};
    use super::*;
    use ratatui::style::Modifier;

    #[test]
    fn current_view_comes_first_and_keys_commands_and_arguments_are_distinct() {
        for vim in [false, true] {
            let mut app = reader();
            app.vim = vim;
            app.mode = Mode::Task;
            app.help();
            let guide = app.help_lines(120);
            assert!(guide[2].to_string().starts_with("Task  ─"));
            for (text, color) in [
                ("Task", theme::LABEL),
                ("Tab", theme::KEY),
                (":deadline", theme::REQUEST),
                (" YYYY-MM-DD", theme::WHEN),
            ] {
                assert!(
                    guide
                        .iter()
                        .flat_map(|line| &line.spans)
                        .any(|span| span.content == text && span.style.fg == Some(color))
                );
            }
            app.monochrome = true;
            let screen = render_size(&app, 120, 26);
            assert!(screen.content().iter().any(|cell| {
                cell.symbol() == ":"
                    && cell.fg == Color::Reset
                    && cell.modifier.contains(Modifier::BOLD)
            }));
        }
    }

    #[test]
    fn columns_follow_the_viewport_and_back_restores_the_original_position() {
        for vim in [false, true] {
            let mut app = reader();
            app.vim = vim;
            app.mode = Mode::Outbox;
            app.workspace = true;
            app.scroll = 9;
            let dir = Path::new(".");
            app.key(dir, Key::Char('?').into()).unwrap();
            assert_eq!(app.scroll, 0);
            let lines = |width| {
                app.preview
                    .as_ref()
                    .unwrap()
                    .lines(&app, width)
                    .iter()
                    .map(Line::to_string)
                    .collect::<Vec<_>>()
            };
            let wide = lines(120);
            let narrow = lines(36);
            assert!(
                wide.iter()
                    .any(|l| l.contains("Edit body") && l.contains("Choose From"))
            );
            assert!(wide.iter().any(|l| l.contains("Ctrl-w O")));
            assert!(narrow[3].contains("Edit body") && narrow[4].contains("Choose From"));
            assert!(narrow.iter().any(|l| l.contains("Contact preferences")));
            render_size(&app, 36, 16);
            app.key(dir, Key::PageDown.into()).unwrap();
            assert_ne!(app.scroll, 0);
            app.key(dir, if vim { Key::Char('h') } else { Key::Esc }.into())
                .unwrap();
            assert_eq!(app.scroll, 9);
            assert!(app.preview.is_none() && app.mode == Mode::Outbox);
        }
    }
}
