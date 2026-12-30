//! The editor pins the displayed snapshot and keeps its command ID across retries.
use super::super::DraftChoice;
use super::context_config::ConfigFile;
use super::*;
use crate::{contexts::Layout as MailLayout, mail::Store};
use anyhow::Context;

const TASK_ACTIONS: &[&str] = &[
    "title",
    "project",
    "unproject",
    "priority",
    "deadline",
    "schedule",
    "note",
    "done",
    "reopen",
    "attach",
    "new-task",
    "subtask",
    "parent",
    "unparent",
    "item",
    "check",
    "remove-item",
];
const LINKED_ACTIONS: &[&str] = &["message-note", "reassign-task", "unlink-task"];
const UNLINKED_ACTIONS: &[&str] = &["assign-task", "message-note"];

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Target {
    Links,
    Search,
    Project,
    Configuration,
    Contexts,
    ContextName,
    Find,
    Task,
    Message,
}

struct Picker {
    action: String,
    choices: Vec<(String, String)>,
    index: usize,
}

impl Picker {
    fn filtered(&self, query: &str, target: Target) -> Vec<&(String, String)> {
        if target == Target::Links {
            let number = query
                .strip_prefix('[')
                .and_then(|n| n.strip_suffix(']'))
                .unwrap_or(query);
            // A typed marker must never select an unrelated URL containing
            // those digits, even when the requested link failed validation.
            if !number.is_empty() && number.bytes().all(|b| b.is_ascii_digit()) {
                let marker = format!("[{number}] ");
                return self
                    .choices
                    .iter()
                    .filter(|(_, row)| row.starts_with(&marker))
                    .collect();
            }
        }
        let q = query.to_lowercase();
        let mut rows: Vec<_> = self
            .choices
            .iter()
            .filter(|(id, label)| {
                id.to_lowercase().contains(&q) || label.to_lowercase().contains(&q)
            })
            .collect();
        // A context called "new" must be reachable even though its name also
        // matches "Add New Context".
        if target == Target::Contexts
            && let Some(i) = rows.iter().position(|(id, _)| id == &q)
        {
            rows[..=i].rotate_right(1);
        }
        rows
    }
}

pub(super) struct Input {
    target: Target,
    text: String,
    cursor: usize,
    id: Uuid,
    pub(super) submitted: bool,
    pub(super) draft: Option<DraftEdit>,
    pub(super) saved_draft: Option<Box<Message>>,
    attach_drafts: HashMap<String, DraftEdit>,
    pub(super) recipients: draft::RecipientReview,
    pub(super) spotlight: Option<Box<spotlight::Palette>>,
    picker: Option<Picker>,
    link_page: isize,
    confirmation: Option<String>,
    clarification_task: Option<(String, i64)>,
    settings_retry: Option<(ConfigFile, String)>,
    completion: Option<(String, usize)>,
}

impl Input {
    fn pick(&mut self, action: &str, choices: Vec<(String, String)>) {
        self.set(String::new());
        self.picker = Some(Picker {
            action: action.to_owned(),
            choices,
            index: 0,
        });
    }

    // Pin exactly the draft revisions offered by the picker. Replies always
    // follow their source message and cannot be attached independently.
    fn attach_choices(&mut self, task: &str, drafts: Vec<DraftChoice>) -> Vec<(String, String)> {
        self.attach_drafts.clear();
        drafts
            .into_iter()
            .map(|d| {
                let key = format!("<reply:{}>", d.id);
                self.attach_drafts.insert(
                    key.clone(),
                    DraftEdit {
                        request_id: self.id,
                        id: d.id,
                        revision: d.revision,
                        action: "task".into(),
                        body: Some(task.to_owned()),
                        cc: None,
                        bcc: None,
                    },
                );
                (
                    key,
                    format!("Draft → {}  {}", clean(&d.to), clean(&d.subject)),
                )
            })
            .collect()
    }

    fn configuration(app: &App) -> Self {
        let mut input = Self::new(Target::Configuration, String::new());
        input.pick(
            "Configuration",
            [
                ("mail", "Mail Accounts"),
                ("slack", "Slack Channels"),
                ("calendars", "Calendars"),
                ("contexts", "Contexts"),
                ("navigation", "Navigation"),
                ("login", "Sign in"),
            ]
            .into_iter()
            .filter(|(id, _)| match *id {
                "login" => app.login.is_some(),
                "navigation" => true,
                _ => app.can_configure() && !app.disconnected && app.reconnect.is_none(),
            })
            .map(|(id, label)| (id.to_owned(), label.to_owned()))
            .collect(),
        );
        input
    }

    fn contexts(app: &App) -> Self {
        let mut input = Self::new(Target::Contexts, String::new());
        let choices = std::iter::once(("+".to_owned(), "Add New Context".to_owned()))
            .chain(
                app.contexts()
                    .map(|name| (name.to_owned(), super::workspaces::status(app, name))),
            )
            .collect();
        input.pick("Configuration / Contexts", choices);
        input
    }

    pub(super) fn links(choices: Vec<(String, String)>) -> Self {
        let mut input = Self::new(Target::Links, String::new());
        input.pick("Web links · Enter opens external site", choices);
        input
    }

    pub(super) fn searching(&self) -> bool {
        matches!(self.target, Target::Search | Target::Find)
    }

    pub(super) fn confirming(&self) -> bool {
        !self.submitted
            && self.settings_retry.is_none()
            && (self.confirmation.is_some()
                || self
                    .draft
                    .as_ref()
                    .is_some_and(|d| matches!(d.action.as_str(), "send" | "discard")))
    }

    // Local commands must remain available when the transport is offline.
    // Never reinterpret draft text, a picker or a submitted edit as one.
    fn plain_command(&self) -> bool {
        matches!(self.target, Target::Task | Target::Message)
            && self.picker.is_none()
            && self.draft.is_none()
            && self.settings_retry.is_none()
            && self.confirmation.is_none()
            && !self.submitted
    }

    pub(super) fn is_quit(&self) -> bool {
        self.plain_command() && self.text.trim() == "q"
    }

    pub(super) fn new(target: Target, text: String) -> Self {
        Self {
            target,
            cursor: text.len(),
            text,
            id: Uuid::new_v4(),
            submitted: false,
            draft: None,
            saved_draft: None,
            attach_drafts: Default::default(),
            recipients: Default::default(),
            spotlight: None,
            picker: None,
            link_page: 0,
            confirmation: None,
            clarification_task: None,
            settings_retry: None,
            completion: None,
        }
    }

    pub(super) fn search_line() -> Self {
        Self::new(Target::Find, String::new())
    }

    pub(super) fn text(&self) -> &str {
        &self.text
    }

    fn set(&mut self, text: String) {
        self.link_page = 0;
        self.cursor = text.len();
        self.text = text;
        if let Some(p) = &mut self.picker {
            p.index = 0;
        }
    }

    pub(super) fn insert(&mut self, text: &str) {
        if self.submitted
            || self.confirmation.is_some()
            || self.draft.is_some()
            || self.text.len() + text.len() > 8192
        {
            return;
        }
        self.completion = None;
        if let Some(palette) = &mut self.spotlight {
            palette.reset();
        }
        self.link_page = 0;
        self.text.insert_str(self.cursor, text);
        self.cursor += text.len();
        if let Some(p) = &mut self.picker {
            p.index = 0;
        }
    }

    pub(super) fn edit_line(&mut self, key: KeyEvent) {
        let ctrl = key.modifiers.contains(KeyModifiers::CONTROL);
        let code = if ctrl && key.code == Key::Char('h') {
            Key::Backspace
        } else {
            key.code
        };
        let prev = self.text[..self.cursor]
            .grapheme_indices(true)
            .next_back()
            .map(|(i, _)| i)
            .unwrap_or(0);
        let next = self.cursor
            + self.text[self.cursor..]
                .graphemes(true)
                .next()
                .unwrap_or("")
                .len();
        match code {
            Key::Char('u') if ctrl => {
                let keep = match self.target {
                    Target::Task if self.text.starts_with("note ") => "note ",
                    Target::Message if self.text.starts_with("message-note ") => "message-note ",
                    _ => "",
                };
                self.set(keep.into());
            }
            Key::Home => self.cursor = 0,
            Key::End => self.cursor = self.text.len(),
            Key::Left => self.cursor = prev,
            Key::Right => self.cursor = next,
            Key::Char(c)
                if !ctrl
                    && !key
                        .modifiers
                        .intersects(KeyModifiers::ALT | KeyModifiers::SUPER)
                    && !c.is_control() =>
            {
                self.insert(&c.to_string())
            }
            Key::Backspace => {
                self.text.replace_range(prev..self.cursor, "");
                self.cursor = prev;
            }
            Key::Delete => self.text.replace_range(self.cursor..next, ""),
            _ => (),
        }
    }

    fn complete(&mut self, actions: &[&str]) {
        let (prefix, index) = self
            .completion
            .take()
            .unwrap_or_else(|| (self.text.trim_start().to_owned(), 0));
        let matches: Vec<_> = actions.iter().filter(|a| a.starts_with(&prefix)).collect();
        if matches.is_empty() {
            return;
        }
        self.set(format!("{} ", matches[index]));
        self.completion = Some((prefix, (index + 1) % matches.len()));
    }

    pub(super) fn render(&self, frame: &mut Frame, area: Rect) {
        let prompt = if self.spotlight.is_some() {
            "// "
        } else if self.picker.is_some() {
            "Find "
        } else if self.target == Target::ContextName {
            "Context name "
        } else if self.target == Target::Project {
            "Project name "
        } else if self.searching() {
            "/ "
        } else {
            ": "
        };
        let line = Line::from(format!("{prompt}{}", clean(&self.text)));
        let w = (prompt.width() + clean(&self.text[..self.cursor]).width()) as u16;
        let skip = w.saturating_sub(area.width.saturating_sub(1));
        frame.render_widget(Paragraph::new(line).scroll((0, skip)), area);
        if area.width > 0 && area.height > 0 {
            frame.set_cursor_position((area.x + w - skip, area.y));
        }
    }

    pub(super) fn choices(&self, frame: &mut Frame, area: Rect, selection: Style) -> bool {
        let Some(picker) = &self.picker else {
            return false;
        };
        let [title, list] =
            Layout::vertical([Constraint::Length(1), Constraint::Min(0)]).areas(area);
        let rows = picker.filtered(&self.text, self.target);
        frame.render_widget(
            Paragraph::new(format!(" {}   ·   {} choices", picker.action, rows.len()))
                .fg(theme::LABEL),
            title,
        );
        let list = if self.target == Target::Links
            && let Some((url, _)) = rows.get(picker.index)
            && list.height >= 2
            && list.width > 0
        {
            // Reserve the same space when moving between short and long URLs.
            // The immutable choice ID is exactly what Enter will open.
            let longest = rows.iter().map(|(url, _)| url.len()).max().unwrap_or(0);
            let height = longest
                .div_ceil(usize::from(list.width))
                .clamp(1, usize::from(list.height / 2)) as u16;
            let [list, caption, preview] = Layout::vertical([
                Constraint::Min(1),
                Constraint::Length(u16::from(list.height > 2)),
                Constraint::Length(height),
            ])
            .areas(list);
            let text = Paragraph::new(url.as_str()).wrap(Wrap { trim: false });
            let pages = text
                .line_count(preview.width)
                .div_ceil(usize::from(preview.height))
                .max(1);
            let page = self.link_page.rem_euclid(pages as isize) as usize;
            let heading = if pages > 1 {
                format!("URL {}/{}  PgUp/PgDn", page + 1, pages)
            } else {
                "URL".into()
            };
            frame.render_widget(Paragraph::new(heading).fg(theme::LABEL), caption);
            let offset = page.saturating_mul(usize::from(preview.height));
            frame.render_widget(
                text.scroll((u16::try_from(offset).unwrap_or(u16::MAX), 0)),
                preview,
            );
            list
        } else {
            list
        };
        let items = rows
            .iter()
            .map(|(_, label)| Line::from(clip(&clean(label), list.width as usize)));
        let mut state = ListState::default().with_selected(Some(picker.index));
        frame.render_stateful_widget(
            List::new(items).highlight_style(selection),
            list,
            &mut state,
        );
        true
    }

    pub(super) fn hint(&self, app: &App) -> String {
        let triage = app.mode == Mode::Triage;
        if let Some(confirm) = &self.confirmation {
            return confirm.clone();
        }
        if self.target == Target::Links {
            return "Number or text · ↑/↓ select · Enter open in browser · Esc cancel".into();
        }
        if self.target == Target::ContextName {
            return "Start with a lowercase letter · up to 32 letters, digits, - or _ · Enter add · Esc back".into();
        }
        if matches!(self.target, Target::Configuration | Target::Contexts) {
            return "Type to filter · ↑/↓ select · Enter open · Esc back".into();
        }
        if let Some(picker) = &self.picker {
            let effect = if triage && ACTIONS.contains(&picker.action.as_str()) {
                "stage"
            } else {
                "apply"
            };
            return format!("Type to filter · ↑/↓ select · Enter {effect} · Esc cancel");
        }
        if self.target == Target::Project {
            return "New project in this session · Enter create · Esc cancel".into();
        }
        if self.target == Target::Search {
            return if app.state.slack_preview
                || app
                    .state
                    .status
                    .live
                    .as_ref()
                    .is_some_and(|s| s["slack_ready"] == true)
            {
                format!(
                    "Search email and Slack in {} · // Global search · Enter search · Esc cancel",
                    app.context()
                )
            } else {
                format!(
                    "Search mail in {} · // Global search · Enter search · Esc cancel",
                    app.context()
                )
            };
        }
        if self.target == Target::Find {
            let scope = if app.preview.is_some()
                || app.detail
                || (app.mode == Mode::Outbox && app.outbox_detail())
            {
                "text"
            } else if app.focus_mail {
                "correspondence"
            } else {
                app.mode.label()
            };
            return format!(
                "Find in {scope} · // Global search · Enter find · n/N repeat · Esc cancel"
            );
        }
        if self.submitted {
            return "Enter retries the same request · Esc cancels editing".into();
        }
        let matches = app
            .completions()
            .iter()
            .filter(|a| a.starts_with(self.text.trim_start()))
            .copied()
            .collect::<Vec<_>>();
        if matches.is_empty() {
            if triage
                && self
                    .text
                    .split_whitespace()
                    .next()
                    .is_some_and(|s| ACTIONS.contains(&s))
            {
                "Enter stage · Ctrl-u clear · Esc cancel".into()
            } else {
                "Enter apply · Ctrl-u clear · Esc cancel".into()
            }
        } else {
            matches.join("  ")
        }
    }

    pub(super) fn confirmation_rows(&self, width: u16) -> u16 {
        self.confirmation.as_ref().map_or(1, |prompt| {
            Paragraph::new(clean(prompt))
                .wrap(Wrap { trim: true })
                .line_count(width)
                .clamp(1, u16::MAX as usize) as u16
        })
    }
}

impl App {
    pub(super) fn completions(&self) -> Vec<&'static str> {
        if self.disconnected && self.login.is_some() {
            return vec!["login", "config"];
        }
        let mut actions = self.actions().to_vec();
        if self.focused_reply().is_some_and(|r| r.can_choose_from()) {
            actions.push("draft-from");
        }
        if self
            .focused_reply()
            .is_some_and(|r| r.source.is_empty() && r.state == "ready")
        {
            actions.extend(["reassign-task", "unlink-task"]);
        }
        if (self.task_focus() || self.mode == Mode::Briefing)
            && let Some(task) = self.planning_task()
        {
            actions.push("calendar");
            if !task.sync_reviews.is_empty() {
                actions.push("resolve");
            }
            if self.suggested_target(task).is_some() {
                actions.push("accept-suggestion");
            }
            if task.clarification.is_some() {
                actions.push("dismiss");
            }
        }
        if self.planning_task().is_some_and(|t| !t.completed) {
            actions.extend(["window", "block"]);
            if self.mode == Mode::Briefing {
                actions.push("done");
            }
        }
        if self.mode == Mode::Calendar && self.overview_event().is_some_and(|e| e.kind == "block") {
            actions.extend(["move-block", "remove-block"]);
        }
        if self.mode == Mode::Ledger {
            if !self.ledger_focus() {
                actions.push("filter");
            }
            if self.selected_order().is_some() {
                actions.push("invoice");
                actions.push("ack-reminder");
            }
            if let Some(message) = self.message()
                && (self.focus_mail || (self.order_focus() && self.selected_order().is_none()))
            {
                if !self.finance_context() {
                    actions.push("link-order");
                    if self.selected_order().is_some() {
                        actions.extend(["reassign-order", "unlink-order"]);
                    }
                }
                if message.in_context(self.context())
                    && message.issue.is_none()
                    && !message
                        .reviewed_contexts
                        .iter()
                        .any(|c| c == self.context())
                {
                    actions.extend(["wrong-context", "add-context", "ignore", "ignore-sender"]);
                }
            }
        }
        if let Some(page) = &self.state.page {
            actions.retain(|name| {
                !matches!(
                    *name,
                    "block" | "window" | "move-block" | "remove-block" | "calendar" | "invoice"
                )
            });
            if self.mode == Mode::Calendar {
                actions.push("refresh");
            }
            if matches!(self.mode, Mode::Triage | Mode::Mail) {
                actions.push("allow-sender");
            }
            if self.mode == Mode::Mail {
                if let Some(message) = self.message().filter(|m| !m.ignored && m.issue.is_none()) {
                    let context = if message.in_context(self.context()) {
                        self.context()
                    } else {
                        message.contexts.first().map_or("", String::as_str)
                    };
                    if !message.reviewed_contexts.iter().any(|c| c == context) {
                        actions.extend(["wrong-context", "add-context", "ignore", "ignore-sender"]);
                    }
                }
                if page.offset > 0 {
                    actions.push("newer")
                }
                if page.offset + page.ids.len() < page.total {
                    actions.push("older")
                }
            }
            if matches!(self.mode, Mode::Triage | Mode::Mail)
                && let Some(message) = self.message()
                && message.email_sender().is_some()
            {
                // Allow removal even when the embedding worker is offline or
                // the user has since reviewed the example in another view.
                if message.similarity_flag().is_some() {
                    actions.push("unignore-similar");
                } else if actions.contains(&"ignore")
                    && self.non_strict_mail(message)
                    && self
                        .state
                        .status
                        .live
                        .as_ref()
                        .is_some_and(|s| s["similarity"]["enabled"] == true)
                {
                    actions.push("ignore-similar");
                }
            }
            if self.message().is_some() && self.focused_reply().is_none() {
                actions.push("thread");
            }
        }
        if self.mode == Mode::Triage {
            if self.message().and_then(|m| self.triage_choice(m)).is_some() {
                actions.push("clear");
            }
            if self.triage_count() > 0 {
                actions.push("apply");
            }
        }
        if self.vim {
            if self.mode == Mode::Triage && self.message().is_some() {
                actions.push("message-note");
            }
            actions.push("q");
        }
        if self.message().is_some_and(Message::external_source) {
            actions.retain(|name| {
                !matches!(
                    *name,
                    "ignore-sender" | "ignore-similar" | "unignore-similar" | "allow-sender"
                )
            });
        }
        if self.state.slack_preview {
            actions.retain(|name| {
                !matches!(*name, "allow-sender" | "refresh")
                    && (!self.task_focus()
                        || matches!(*name, "done" | "reopen" | "note" | "attach" | "q"))
            });
        }
        actions.push("config");
        if self.login.is_some() {
            actions.push("login");
        }
        if self.has_exports() {
            actions.push("exports");
        }
        if self.has_sync_details() {
            actions.push("sync");
        }
        actions
    }

    fn actions(&self) -> &'static [&'static str] {
        if self.mode == Mode::Calendar {
            return &["filter", "date"];
        }
        if self.mode == Mode::Briefing || self.ledger_focus() {
            return &["filter"];
        }
        if self.task_focus() {
            return if self.todo().is_some() {
                TASK_ACTIONS
            } else {
                &["new-task"]
            };
        }
        let Some(m) = self.message() else { return &[] };
        if let Some(reply) = &m.reply {
            return reply.actions(&m.mail.from, &m.mail.to);
        }
        if m.ignored {
            return &[];
        }
        let context = if m.in_context(self.context()) {
            self.context()
        } else {
            m.contexts.first().map_or("", String::as_str)
        };
        let reviewed = m.reviewed_contexts.iter().any(|c| c == context);
        if m.issue.is_some() && !reviewed {
            &[
                "message-note",
                "reassign-task",
                "unlink-task",
                "acknowledge",
                "needs-reply",
            ]
        } else if m.issue.is_some() {
            LINKED_ACTIONS
        } else if self.mode == Mode::Triage {
            ACTIONS
        } else if reviewed {
            UNLINKED_ACTIONS
        } else {
            &[
                "assign-task",
                "message-note",
                "needs-reply",
                "needs-action",
                "acknowledge",
            ]
        }
    }

    pub(super) fn begin(&mut self, text: &str) -> Result<()> {
        if (!self.vim && self.login.is_none()) || !text.is_empty() {
            ensure!(!self.disconnected, "Reconnect before editing");
            ensure!(
                !self.actions().is_empty()
                    || text.is_empty()
                    || (self.state.page.is_some()
                        && matches!(self.mode, Mode::Mail | Mode::Triage)),
                "Select an available message first"
            );
        }
        let target = if self.task_focus() || self.mode.global() {
            Target::Task
        } else {
            Target::Message
        };
        self.input = Some(Input::new(target, text.into()));
        Ok(())
    }

    pub(super) fn edit_key(&mut self, dir: &Path, key: KeyEvent) -> Result<()> {
        let input = self.input.as_ref().unwrap();
        if input.spotlight.is_some() {
            return self.spotlight_key(dir, key);
        }
        if input.searching()
            && input.text.is_empty()
            && key.code == Key::Char('/')
            && !key
                .modifiers
                .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER)
        {
            self.input.as_mut().unwrap().spotlight = Some(Box::default());
            return Ok(());
        }
        let actions = self.completions();
        let input = self.input.as_mut().unwrap();
        if key.code == Key::Esc {
            self.input = match input.target {
                Target::Contexts => Some(Input::configuration(self)),
                Target::ContextName if input.confirmation.is_none() => Some(Input::contexts(self)),
                _ => None,
            };
            return Ok(());
        }
        if key.code == Key::Enter {
            return self.submit(dir);
        }
        if input.submitted || input.confirmation.is_some() {
            return Ok(());
        }
        if key.code != Key::Tab {
            input.completion = None;
        }
        if let Some(p) = &mut input.picker {
            if input.target == Target::Links && matches!(key.code, Key::PageDown | Key::PageUp) {
                input.link_page += if key.code == Key::PageDown { 1 } else { -1 };
                return Ok(());
            }
            input.link_page = 0;
            match key.code {
                Key::Down | Key::Tab => {
                    p.index = (p.index + 1).min(
                        p.filtered(&input.text, input.target)
                            .len()
                            .saturating_sub(1),
                    );
                    return Ok(());
                }
                Key::Up | Key::BackTab => {
                    p.index = p.index.saturating_sub(1);
                    return Ok(());
                }
                _ => (),
            }
            p.index = 0;
        }
        match key.code {
            Key::Tab
                if !matches!(
                    input.target,
                    Target::Search | Target::Find | Target::Project | Target::ContextName
                ) =>
            {
                input.complete(&actions)
            }
            _ => input.edit_line(key),
        }
        Ok(())
    }

    fn choices(&self, action: &str) -> Vec<(String, String)> {
        let msg = self.message();
        match action {
            "draft-from" => self
                .focused_reply()
                .into_iter()
                .flat_map(|r| &r.senders)
                .map(|from| (from.clone(), from.clone()))
                .collect(),
            "filter" if self.mode.global() => self.overview_filters(),
            "filter" => self
                .ledger_filters()
                .iter()
                .map(|name| ((*name).into(), (*name).into()))
                .collect(),
            "link-order" | "reassign-order" => self
                .state
                .ledger
                .orders
                .iter()
                .filter(|o| !msg.is_some_and(|m| o.messages.contains(&m.mail.id)))
                .map(|o| {
                    (
                        o.key.clone(),
                        format!(
                            "{}  {}  {}",
                            o.key,
                            o.merchant,
                            o.items
                                .iter()
                                .map(|i| i.name.as_str())
                                .collect::<Vec<_>>()
                                .join(", ")
                        ),
                    )
                })
                .collect(),
            "wrong-context" | "add-context" => self
                .contexts()
                .filter(|c| msg.is_some_and(|m| self.valid_destination(m, c)))
                .map(|name| (name.into(), name.into()))
                .collect(),
            "assign-task" | "reassign-task" | "parent" => self
                .state
                .todos
                .iter()
                .filter(|t| {
                    if action == "parent" {
                        t.context == self.context() && t.key != self.task
                    } else {
                        msg.is_some_and(|m| {
                            m.in_context(&t.context)
                                && m.issue.as_ref() != Some(&t.key)
                                && (self.mode == Mode::Mail || t.context == self.context())
                        })
                    }
                })
                .map(|t| {
                    (
                        t.key.clone(),
                        format!(
                            "{}  {}  {}  {}",
                            t.key,
                            t.context,
                            if t.completed { "✓" } else { "○" },
                            t.title
                        ),
                    )
                })
                .collect(),
            "project" => self
                .state
                .projects
                .iter()
                .filter(|p| p.context == self.context())
                .map(|p| (p.name.clone(), p.name.clone()))
                .collect(),
            "check" | "remove-item" => self
                .todo()
                .into_iter()
                .flat_map(|t| &t.checklist)
                .enumerate()
                .map(|(i, item)| {
                    (
                        (i + 1).to_string(),
                        format!(
                            "{}  [{}]  {}",
                            i + 1,
                            if item.done { "✓" } else { " " },
                            item.text
                        ),
                    )
                })
                .collect(),
            "attach" => self
                .state
                .messages
                .iter()
                .filter(|m| m.in_context(self.context()) && m.issue.is_none() && !m.ignored)
                .map(|m| {
                    (
                        m.mail.id.clone(),
                        format!(
                            "{}  {}  {}{}",
                            index::date(&m.mail.date, false),
                            index::sender(&m.mail.from),
                            m.slack
                                .as_ref()
                                .map(|s| format!("{}  ", s.label()))
                                .unwrap_or_default(),
                            m.mail.subject
                        ),
                    )
                })
                .collect(),
            _ => Vec::new(),
        }
    }

    pub(super) fn search(&mut self, dir: &Path, query: String) -> Result<()> {
        let text = query.trim().to_owned();
        if self.state.page.is_some() {
            return self.load_page(dir, 0, text);
        }
        self.search_offline(dir, text, false)
    }

    pub(super) fn search_offline(&mut self, dir: &Path, text: String, global: bool) -> Result<()> {
        let matches = if text.is_empty() {
            Default::default()
        } else {
            let layout = MailLayout::new(&dir.join("worker"))?;
            Store::open(&layout)?
                .phrase_ids(crate::prototype::CONTEXT, &text)?
                .into_iter()
                .collect()
        };
        let search = Search { text, matches };
        if global {
            let index = std::iter::once(self.context_index)
                .chain(0..self.state.policies.len())
                .find(|&index| {
                    let policy = &self.state.policies[index];
                    policy.has("Mail")
                        && self.state.messages.iter().any(|m| {
                            m.reply.is_none() && m.in_context(&policy.name) && search.matches(m)
                        })
                })
                .context("No matching messages")?;
            self.change_context(index)?;
        }
        self.mode(Mode::Mail)?;
        self.search = search;
        self.input = None;
        self.select(dir, 0);
        Ok(())
    }

    pub(super) fn submit(&mut self, dir: &Path) -> Result<()> {
        let input = self.input.as_mut().unwrap();
        if input.target == Target::Project {
            ensure!(!self.disconnected, "Reconnect before editing");
            let name = input.text.clone();
            ensure!(!name.trim().is_empty(), "Enter a project name");
            let request_id = input.id;
            input.submitted = true;
            let response = call(
                dir,
                Request::SessionProject {
                    context: self.context().to_owned(),
                    name,
                    request_id,
                },
            )?;
            self.input = None;
            self.notice = format!(
                "Project · {}",
                response["project"].as_str().unwrap_or_default()
            );
            self.refresh(dir);
            return Ok(());
        }
        if input.target == Target::Search {
            let query = input.text.clone();
            return self.search(dir, query);
        }
        if input.target == Target::Find {
            let query = input.text.trim().to_lowercase();
            self.input = None;
            return self.find_here(dir, query);
        }
        if input.plain_command() {
            match input.text.trim() {
                "login" => return self.sign_in(),
                "config" => {
                    if self.can_configure() && !self.disconnected && self.reconnect.is_none() {
                        self.load_settings(dir)?;
                    }
                    self.input = Some(Input::configuration(self));
                    return Ok(());
                }
                _ => (),
            }
        }
        ensure!(
            !self.disconnected || input.target == Target::Configuration,
            "Reconnect before editing"
        );
        if let Some((file, text)) = input.settings_retry.clone() {
            return self.edit_settings(dir, file, Some(text));
        }
        if input.target == Target::ContextName {
            let name = input.text.trim().to_owned();
            let confirmed = input.confirmation.is_some();
            return self.add_context(dir, &name, confirmed);
        }
        if let Some(p) = &input.picker {
            let value = p
                .filtered(&input.text, input.target)
                .get(p.index)
                .context("No matching choice")?
                .0
                .clone();
            if input.target == Target::Configuration {
                let file = match value.as_str() {
                    "login" => return self.sign_in(),
                    "navigation" => ConfigFile::Navigation,
                    _ if self.disconnected => anyhow::bail!("Reconnect before editing"),
                    "mail" => ConfigFile::Mail,
                    "slack" => ConfigFile::Slack,
                    "calendars" => ConfigFile::Calendars,
                    "contexts" => {
                        self.input = Some(Input::contexts(self));
                        return Ok(());
                    }
                    _ => anyhow::bail!("Unknown configuration entry"),
                };
                return self.edit_settings(dir, file, None);
            }
            if input.target == Target::Contexts {
                if value == "+" {
                    self.input = Some(Input::new(Target::ContextName, String::new()));
                    return Ok(());
                }
                return self.edit_settings(dir, ConfigFile::Description(value), None);
            }
            if input.target == Target::Links {
                reading::open_link(&value)?;
                self.input = None;
                return Ok(());
            }
            input.set(format!("{} {value}", p.action));
            input.picker = None;
        }
        let line = input.text.clone();
        let (verb, arg) = line
            .trim()
            .split_once(char::is_whitespace)
            .unwrap_or((line.trim(), ""));
        let verb = if verb == "assign-issue" {
            "assign-task"
        } else {
            verb
        };
        let target = input.target;
        let id = input.id;
        let confirmed = input.confirmation.is_some();
        ensure!(
            verb != "q" && self.completions().contains(&verb),
            "Choose an action with Tab"
        );
        if matches!(verb, "resolve" | "done") && target == Target::Task {
            ensure!(arg.is_empty(), "Use :{verb} without arguments");
            if self.show_task_decision(verb == "resolve")? {
                return Ok(());
            }
        }
        if verb == "exports" {
            ensure!(arg.is_empty(), "Use :exports without arguments");
            return self.show_exports(dir);
        }
        if verb == "sync" {
            ensure!(arg.is_empty(), "Use :sync without arguments");
            return self.show_sync(dir);
        }
        ensure!(
            !matches!(verb, "config" | "login"),
            "Use :{verb} without arguments"
        );
        if self.mode == Mode::Triage {
            if matches!(verb, "apply" | "clear") {
                ensure!(arg.is_empty(), "Use :{verb} without arguments");
                return if verb == "apply" {
                    self.review_triage(triage::Scope::Current)
                } else {
                    self.clear_choice()
                };
            }
            // A repeated bare destination command clears the current choice
            // before the picker opens. Other actions toggle in stage().
            if arg.is_empty()
                && matches!(verb, "assign-task" | "wrong-context" | "add-context")
                && self.repeats_choice(verb, arg)
            {
                return self.clear_choice();
            }
        }
        if let Some(action) = verb.strip_suffix("-draft") {
            ensure!(arg.is_empty(), "Use :{verb} without arguments");
            return self.begin_draft(dir, id, action, None);
        }
        if verb == "draft-cc" {
            return self.begin_draft(dir, id, "cc", (!arg.is_empty()).then(|| arg.to_owned()));
        }
        if verb == "draft-from" && !arg.is_empty() {
            let address = arg.trim();
            ensure!(
                self.focused_reply()
                    .is_some_and(|r| r.senders.iter().any(|a| a == address)),
                "Choose one of the configured addresses with :draft-from"
            );
            return self.begin_draft(dir, id, "from", Some(address.to_owned()));
        }
        if verb == "refresh" {
            call(dir, Request::RefreshCalendar)?;
            self.input = None;
            self.notice = "Requested a new read-only iCloud snapshot".into();
            return Ok(());
        }
        if verb == "allow-sender" && !arg.is_empty() {
            let address = mail::mailbox(arg).context("Choose one exact sender address")?;
            if !confirmed {
                self.input.as_mut().unwrap().confirmation =
                    Some(format!("Allow future mail from {address}? Enter / Esc"));
                return Ok(());
            }
            self.input.as_mut().unwrap().submitted = true;
            let result = call(
                dir,
                Request::AllowSender {
                    address,
                    request_id: id,
                },
            )?;
            self.input = None;
            self.notice = if result["removed"] == true {
                "Allowed future mail from this sender"
            } else {
                "No such sender rule"
            }
            .into();
            return Ok(());
        }
        if matches!(verb, "older" | "newer" | "thread") {
            ensure!(arg.is_empty(), "Use this command without arguments");
            let page = self.state.page.as_ref().context("Live archive only")?;
            if verb == "thread" {
                let thread = self.message().context("Select a message")?.thread.clone();
                return self.load_page(dir, 0, format!("thread:{thread}"));
            }
            let offset = if verb == "older" {
                page.offset + page.ids.len()
            } else {
                page.offset.saturating_sub(80)
            };
            return self.load_page(dir, offset, page.query.clone());
        }
        if arg.is_empty()
            && matches!(
                verb,
                "wrong-context"
                    | "draft-from"
                    | "add-context"
                    | "allow-sender"
                    | "assign-task"
                    | "reassign-task"
                    | "project"
                    | "parent"
                    | "attach"
                    | "check"
                    | "remove-item"
                    | "filter"
                    | "link-order"
                    | "reassign-order"
            )
        {
            let choices = if verb == "allow-sender" {
                let values: Vec<String> =
                    serde_json::from_value(call(dir, Request::IgnoredSenders)?)?;
                values
                    .into_iter()
                    .map(|address| (address.clone(), address))
                    .collect()
            } else if verb == "attach" && self.state.page.is_some() && !self.state.slack_preview {
                let context = self.context().to_owned();
                let drafts = call(dir, Request::AttachDrafts { context })
                    .and_then(|v| Ok(serde_json::from_value(v)?));
                let mail = self.choices(verb);
                match drafts {
                    Ok(drafts) => {
                        let mut choices = self
                            .input
                            .as_mut()
                            .unwrap()
                            .attach_choices(&self.task, drafts);
                        choices.extend(mail);
                        choices
                    }
                    // Keep attaching mail available with an older server.
                    Err(_) if !mail.is_empty() => {
                        self.notice = "Drafts unavailable · showing mail only".into();
                        mail
                    }
                    Err(err) => return Err(err),
                }
            } else {
                self.choices(verb)
            };
            ensure!(!choices.is_empty(), "No available choices for {verb}");
            self.input.as_mut().unwrap().pick(verb, choices);
            return Ok(());
        }
        if matches!(verb, "block" | "window" | "move-block" | "remove-block") {
            self.begin_reserve(verb, arg.trim())?;
            self.input = None;
            return Ok(());
        }
        if verb == "calendar" {
            ensure!(arg.is_empty(), "Use :calendar without an argument");
            self.open_reservation()?;
            self.input = None;
            return Ok(());
        }
        if verb == "date" {
            if arg.trim().is_empty() {
                self.input.as_mut().unwrap().set("date ".into());
                self.notice = "Enter YYYY-MM-DD or today".into();
                return Ok(());
            }
            self.overview_date(arg.trim())?;
            self.detail = false;
            self.scroll = 0;
            self.input = None;
            self.select(dir, 0);
            return Ok(());
        }
        if verb == "filter" {
            if self.mode.global() {
                self.overview_filter(arg.trim())?;
                self.detail = false;
                self.scroll = 0;
            } else {
                self.set_ledger_filter(arg)?;
            }
            self.input = None;
            self.select(dir, 0);
            return Ok(());
        }
        if verb == "invoice" {
            ensure!(arg.is_empty(), "Use :invoice without an argument");
            self.show_invoices(dir)?;
            self.input = None;
            return Ok(());
        }
        if !confirmed && verb == "subtask" {
            ensure!(!arg.trim().is_empty(), "Use :subtask Title");
            let parent = &self.todo().context("Select a parent first")?.key;
            self.input.as_mut().unwrap().confirmation =
                Some(format!("Create child of {parent}? Enter / Esc"));
            return Ok(());
        }
        if matches!(verb, "accept-suggestion" | "dismiss") {
            ensure!(arg.is_empty(), "Use :{verb} without arguments");
            let task = self.planning_task().context("Select a task first")?;
            let pinned = (task.key.clone(), task.revision);
            if !confirmed {
                let prompt = self.clarification_prompt(task, verb)?;
                let input = self.input.as_mut().unwrap();
                input.clarification_task = Some(pinned);
                input.confirmation = Some(prompt);
                return Ok(());
            }
            ensure!(
                self.input.as_ref().unwrap().clarification_task.as_ref() == Some(&pinned),
                "Task changed · Esc to cancel and review again"
            );
        }
        // Triage decisions are reversible until Apply. Outside Triage
        // ignoring mail writes immediately, as do the similarity rules.
        if self.mode == Mode::Triage && ACTIONS.contains(&verb) {
            return self.stage(dir, id, &line);
        }
        if matches!(verb, "wrong-context" | "add-context") {
            ensure!(
                self.message()
                    .is_some_and(|m| self.valid_destination(m, arg.trim())),
                "Choose a different available context"
            );
        }
        let ask_before_ignoring = match verb {
            "ignore-similar" => self.preferences.confirm_ignore_similar,
            "ignore-sender" | "ignore" | "unignore-similar" => true,
            _ => false,
        };
        if !confirmed && ask_before_ignoring {
            ensure!(arg.is_empty(), "Use :{verb} without arguments");
            let prompt = if verb == "ignore" && self.message().is_some_and(|m| m.similar_example) {
                "Ignore this message and remove its trial example? Acknowledge to keep it. Enter / Esc".into()
            } else if verb == "ignore" {
                "Ignore this message in every context? Enter / Esc".into()
            } else {
                let from = self
                    .message()
                    .unwrap()
                    .email_sender()
                    .context("No unique From address")?;
                match verb {
                    "ignore-similar" => format!(
                        "Send excerpts to Mistral for this example and unread mail from {from}, now and in future? Save the rule now. Review Ack for the example and Ignore for matches with W. Enter / Esc"
                    ),
                    "unignore-similar" => {
                        format!("Clear all trial examples and flags for {from}? Enter / Esc")
                    }
                    _ => format!("Hide {from} in all contexts, including future mail? Enter / Esc"),
                }
            };
            self.input.as_mut().unwrap().confirmation = Some(prompt);
            return Ok(());
        }
        // A shared invoice may have several links. Act on the order in
        // focus by default and leave the other orders untouched.
        let line = if matches!(verb, "unlink-order" | "ack-reminder") && arg.is_empty() {
            format!(
                "{verb} {}",
                self.selected_order().context("Select an order")?.key
            )
        } else {
            line.clone()
        };
        let request = if verb == "attach"
            && let Some(edit) = self.input.as_ref().unwrap().attach_drafts.get(arg.trim())
        {
            Request::Draft(edit.clone())
        } else if matches!(verb, "reassign-task" | "unlink-task")
            && let Some(reply) = self.focused_reply()
        {
            ensure!(
                verb != "unlink-task" || arg.is_empty(),
                "Use :unlink-task without arguments"
            );
            Request::Draft(reply.edit(self.message().unwrap(), id, "task", Some(arg.trim().into())))
        } else if target == Target::Task && verb != "attach" {
            let (key, revision) = if verb == "new-task" {
                (self.context().to_owned(), 0)
            } else {
                let t = self.planning_task().context("Select a task first")?;
                (t.key.clone(), t.revision)
            };
            Request::Edit(Edit {
                request_id: id,
                key,
                revision,
                line: line.clone(),
            })
        } else {
            let (message, line) = if verb == "attach" {
                let m = self
                    .state
                    .messages
                    .iter()
                    .find(|m| {
                        m.mail.id == arg.trim()
                            && m.in_context(self.context())
                            && !m.ignored
                            && m.issue.is_none()
                    })
                    .context("Choose unlinked mail from this context")?;
                (m, format!("assign-task {}", self.task))
            } else {
                (
                    self.message().context("Select a message first")?,
                    line.clone(),
                )
            };
            parse_line(&line)?;
            let context = if message.in_context(self.context()) {
                Some(self.context().to_owned())
            } else {
                message.contexts.first().cloned()
            };
            Request::Review(Review {
                request_id: id,
                line,
                message_id: message.mail.id.clone(),
                revision: message.revision,
                context,
            })
        };
        let selected = self.message().map(|m| m.mail.id.clone());
        self.input.as_mut().unwrap().submitted = true;
        let note_revision = match &request {
            Request::Review(r) if verb == "message-note" => Some(r.revision),
            _ => None,
        };
        let result = call(dir, request)?;
        if let (Some(revision), Some(id)) = (note_revision, selected.as_deref()) {
            self.triage.revision_advanced(id, revision);
        }
        self.input = None;
        self.scroll = 0;
        self.detail = false;
        self.motion.clear_detail();
        self.notice = match verb {
            "acknowledge" => "Acknowledged".into(),
            "ignore" => "Ignored message".into(),
            "ignore-sender" => "Sender ignored".into(),
            "ignore-similar" => "Example saved · review choices with W in Triage".into(),
            "unignore-similar" => "Trial examples and flags cleared for this sender".into(),
            "wrong-context" => format!("Moved to {}", arg.trim()),
            "add-context" => format!("Also in {}", arg.trim()),
            "unlink-task" => "Message unlinked".into(),
            "dismiss" => "Clarification dismissed · task kept".into(),
            "accept-suggestion" => {
                format!(
                    "Suggestion applied · {}",
                    result["issue"].as_str().unwrap_or("Task")
                )
            }
            "link-order" | "reassign-order" => format!("Linked to order {}", arg.trim()),
            "unlink-order" => "Order link removed".into(),
            "ack-reminder" => "Return reminder acknowledged".into(),
            "message-note" if self.state.page.is_some() => "Message note saved".into(),
            "message-note" => "Message note saved locally".into(),
            _ if self.state.page.is_some() => {
                format!("{} saved", result["issue"].as_str().unwrap_or("Task"))
            }
            _ => format!(
                "{} saved locally",
                result["issue"].as_str().unwrap_or("Task")
            ),
        };
        if let Some(key) = result["issue"].as_str()
            && (matches!(
                verb,
                "needs-reply" | "needs-action" | "assign-task" | "new-task" | "subtask"
            ) || (verb == "accept-suggestion" && self.mode == Mode::Task))
        {
            self.task = key.to_owned();
            if result["draft"].is_string() {
                self.notice.push_str(" · Draft requested");
            }
        }
        if verb == "attach" {
            self.remember_linked(arg.trim().to_owned());
        }
        self.refresh(dir);
        if verb == "ignore-similar"
            && !self.disconnected
            && self.message().is_some_and(|m| {
                Some(&m.mail.id) == selected.as_ref()
                    && self.triage_choice(m) == Some(("acknowledge", true))
            })
        {
            self.select(dir, 1);
        }
        if let Some(id) = result["draft"]
            .as_str()
            .and_then(|id| id.parse::<Uuid>().ok())
        {
            self.select_draft(dir, id);
        }
        if matches!(verb, "link-order" | "reassign-order") && !self.disconnected {
            self.open_order(&arg.trim().trim_start_matches('#').to_ascii_uppercase());
            if let Some(id) = selected {
                self.remember_linked(id);
            }
            self.select(dir, 0);
        }
        Ok(())
    }

    pub(super) fn confirm_context(&mut self, name: &str) {
        let mut input = Input::new(Target::ContextName, name.into());
        input.confirmation = Some("Enter adds the context and reopens the workspace, closing local panes and unsent input · Esc cancels".into());
        self.input = Some(input);
    }

    pub(super) fn retry_settings(&mut self, file: ConfigFile, text: String, error: anyhow::Error) {
        let mut input = Input::new(Target::Message, "config".into());
        input.settings_retry = Some((file, text));
        input.confirmation = Some(format!(
            "{} · Enter to edit again · Esc to cancel",
            clean(&error.to_string())
        ));
        self.input = Some(input);
    }

    pub(super) fn select_draft(&mut self, dir: &Path, id: Uuid) {
        if let Some(message) = self
            .state
            .messages
            .iter()
            .find(|m| m.reply.as_ref().is_some_and(|r| r.id == id))
            && let Some(task) = &message.issue
        {
            self.mail_by_parent
                .insert(task.clone(), message.mail.id.clone());
            if self.mode == Mode::Task {
                self.select(dir, 0);
            }
        }
    }

    fn show_invoices(&mut self, dir: &Path) -> Result<()> {
        let order = self.selected_order().context("Select an order first")?;
        let mut lines = vec![Line::from(
            format!("Invoices · {}", clean(&order.key)).fg(theme::LABEL),
        )];
        let mut shown = std::collections::HashSet::new();
        for id in &order.invoices {
            let Some(message) = self
                .state
                .messages
                .iter()
                .find(|m| !m.ignored && &m.mail.id == id)
            else {
                continue;
            };
            lines.push(Line::default());
            lines.push(header("Message", &message.mail.subject));
            for doc in &message.mail.invoice_files {
                if !shown.insert(&doc.id) {
                    continue;
                }
                let path = mail::invoice_path(dir, doc)?;
                lines.push(header(
                    "File",
                    &format!("{} · {} bytes", doc.name, doc.size),
                ));
                lines.push(header("Local PDF", &path.display().to_string()));
            }
            if message.mail.invoice_pending {
                lines.push("Invoice storage pending · retry scheduled".into());
            } else if message.mail.invoice_files.is_empty() {
                lines.push("Invoice referenced in mail · no PDF attached".into());
            }
        }
        if lines.len() == 1 {
            lines.push("No invoice recorded for this order.".into());
        }
        self.preview = Some(Preview::Text(lines));
        self.scroll = 0;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn configuration_is_one_command_and_exact_context_names_take_priority() {
        let mut app = display_tests::reader();
        app.state.status.live = Some(serde_json::json!({"settings":true}));
        app.state.policies[0].name = "new".into();
        let commands = app.completions();
        assert!(commands.contains(&"config"));
        for old in ["accounts", "contexts", "slack"] {
            assert!(!commands.contains(&old));
        }
        let picker = Input::contexts(&app).picker.unwrap();
        assert_eq!(
            picker.filtered("", Target::Contexts)[0].1,
            "Add New Context"
        );
        assert_eq!(picker.filtered("NEW", Target::Contexts)[0].0, "new");
    }

    #[test]
    fn attach_picker_pins_unassigned_draft_revision_and_task() {
        let mut input = Input::new(Target::Task, "attach".into());
        let id = Uuid::new_v4();
        let choices = input.attach_choices(
            "PILOT-12",
            vec![DraftChoice {
                id,
                revision: 3,
                to: "friend@example.test".into(),
                subject: "Proofs".into(),
            }],
        );
        input.pick("attach", choices);
        let (key, label) = input
            .picker
            .as_ref()
            .unwrap()
            .filtered("proofs", Target::Task)[0];
        assert_eq!(label, "Draft → friend@example.test  Proofs");
        let edit = &input.attach_drafts[key];
        assert_eq!((edit.id, edit.revision), (id, 3));
        assert_eq!(edit.request_id, input.id);
        assert_eq!(edit.action, "task");
        assert_eq!(edit.body.as_deref(), Some("PILOT-12"));
        assert!(edit.cc.is_none() && edit.bcc.is_none());
    }

    #[test]
    fn link_numbers_are_exact_and_search_keeps_the_original_destinations() {
        let input = Input::links(vec![
            (
                "https://one.example/23".into(),
                "[1]  one.example  ·  More".into(),
            ),
            (
                "https://two.example/test".into(),
                "[2]  two.example  ·  More".into(),
            ),
            (
                "https://three.example/".into(),
                "[23]  three.example  ·  More".into(),
            ),
        ]);
        let picker = input.picker.unwrap();
        for query in ["2", "[2]", "/test", "TWO"] {
            let rows = picker.filtered(query, Target::Links);
            assert_eq!(rows.len(), 1);
            assert_eq!(rows[0].0, "https://two.example/test");
            assert!(rows[0].1.starts_with("[2]"));
        }
        assert!(picker.filtered("3", Target::Links).is_empty());
        assert_eq!(picker.filtered("more", Target::Links).len(), 3);
    }

    #[test]
    fn selected_link_is_readable_before_opening_even_when_longer_than_the_screen() {
        let mut app = display_tests::reader();
        app.input = Some(Input::links(vec![
            (
                "https://parts.example/test".into(),
                "[1]  parts.example  ·  Service code".into(),
            ),
            (
                format!("https://news.example/{}end", "x".repeat(140)),
                "[2]  news.example  ·  News".into(),
            ),
        ]));
        let screen = |app: &App| {
            display_tests::render_size(app, 40, 12)
                .content()
                .iter()
                .map(|cell| cell.symbol())
                .collect::<String>()
        };
        let dir = Path::new("/nonexistent-pilot");
        assert!(screen(&app).contains("https://parts.example/test"));
        app.key(dir, KeyEvent::from(Key::Down)).unwrap();
        assert!(screen(&app).contains("https://news.example/"));
        assert!(screen(&app).contains("URL 1/2"));
        app.key(dir, KeyEvent::from(Key::PageDown)).unwrap();
        assert!(screen(&app).contains("URL 2/2"));
        assert!(screen(&app).contains("xxxxend"));
        app.key(dir, KeyEvent::from(Key::PageUp)).unwrap();
        assert!(screen(&app).contains("https://news.example/"));
        app.key(dir, KeyEvent::from(Key::Esc)).unwrap();
        assert!(app.input.is_none());
    }

    #[test]
    fn completion_cycles_only_matching_actions_and_preserves_a_note() {
        let mut input = Input::new(Target::Message, " needs-".into());
        input.complete(ACTIONS);
        assert_eq!(input.text, "needs-reply ");
        input.complete(ACTIONS);
        assert_eq!(input.text, "needs-action ");
        input.insert("schedule delivery");
        input.complete(ACTIONS);
        assert_eq!(input.text, "needs-action schedule delivery");
    }

    #[test]
    fn archive_ignore_still_confirms_before_an_immediate_write() {
        for vim in [false, true] {
            let mut app = display_tests::reader();
            app.vim = vim;
            app.mode = Mode::Mail;
            app.state.page = Some(Default::default());
            app.state.page.as_mut().unwrap().ids.push("first".into());
            app.state.messages[0].issue = None;
            let dir = Path::new("/nonexistent-pilot");
            app.key(dir, KeyEvent::from(Key::Char('x'))).unwrap();
            let input = app.input.as_ref().unwrap();
            assert_eq!(input.text, "ignore");
            assert!(input.confirmation.is_some());
            app.key(dir, KeyEvent::from(Key::Esc)).unwrap();
            assert!(app.input.is_none());
            assert!(!app.state.messages[0].ignored);
        }
    }

    #[test]
    fn ctrl_h_backspaces_one_grapheme_in_both_input_keymaps() {
        for vim in [false, true] {
            let mut app = display_tests::reader();
            app.vim = vim;
            app.begin("message-note a\u{301}b").unwrap();
            let dir = Path::new("/nonexistent-pilot");
            let backspace = KeyEvent::new(Key::Char('h'), KeyModifiers::CONTROL);
            app.key(dir, KeyEvent::from(Key::Left)).unwrap();
            app.key(dir, backspace).unwrap();
            let input = app.input.as_ref().unwrap();
            assert_eq!(input.text, "message-note b");
            assert_eq!(input.cursor, "message-note ".len());

            app.key(dir, KeyEvent::from(Key::Home)).unwrap();
            app.key(dir, backspace).unwrap();
            assert_eq!(app.input.as_ref().unwrap().text, "message-note b");
        }
    }
}
