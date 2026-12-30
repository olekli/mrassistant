use super::{
    ACTIONS, DraftEdit, Edit, Message, Reply, Request, Review, Snapshot, Todo, call, mail,
    parse_line, snapshot,
};
use anyhow::{Result, ensure};
use crossterm::event::{
    self, DisableBracketedPaste, EnableBracketedPaste, Event, KeyCode as Key, KeyEvent,
    KeyEventKind, KeyModifiers,
};
use ratatui::{
    Frame,
    layout::{Constraint, Layout, Rect},
    style::{Color, Style, Stylize},
    text::{Line, Span},
    widgets::{List, ListState, Paragraph, Wrap},
};
use std::collections::HashMap;
use std::io::{self, IsTerminal, Write};
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};
use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;
use uuid::Uuid;

#[cfg(test)]
use super::CONTEXTS;
mod body;
mod clarification;
mod compose;
mod context_config;
mod draft;
mod exports;
mod folds;
mod global;
mod help;
mod ledger;
mod login;
mod navigation;
mod neomutt;
mod outbox;
mod overview;
pub(super) mod pager;
pub(super) mod preferences;
mod prefetch;
mod reading;
mod render;
mod reserve;
mod slack;
mod spotlight;
mod sync;
mod task_review;
mod theme;
mod triage;
mod vim;
mod workspaces;
use compose::{Input, Target};
use navigation::{BarCursor, WorkspaceBars};
use neomutt::Reader;
pub(super) use outbox::run as outbox;
use preferences::Preferences;
#[cfg(test)]
mod display_tests;
mod index;

// Bound prose, not the workspace or its tables. Both pagers soft-wrap
// their own copy so resizing never introduces newlines into the mail.
const READING_COLUMNS: u16 = 84;

// Mail and remote titles are untrusted terminal data.
fn clean(value: &str) -> String {
    value
        .chars()
        .map(|c| {
            if c.is_control() || matches!(c,'\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}') {
                ' '
            } else {
                c
            }
        })
        .collect()
}

// Keep list rows bounded and avoid clipping in the middle of a grapheme.
fn clip(text: &str, width: usize) -> String {
    if text.width() <= width {
        return text.to_owned();
    }
    if width == 0 {
        return String::new();
    }
    let mut left = width - 1;
    let mut out = String::new();
    for cell in text.graphemes(true) {
        let Some(next) = left.checked_sub(cell.width()) else {
            break;
        };
        left = next;
        out.push_str(cell);
    }
    out.push('…');
    out
}

fn excerpt(text: &str, width: usize, limit: usize) -> Vec<Line<'static>> {
    let mut lines = vec![];
    let mut current = String::new();
    let text = clean(text);
    for word in text.split_whitespace() {
        if !current.is_empty()
            && current.width() + word.width() + 1 > width
            && lines.len() + 1 < limit
        {
            lines.push(Line::from(body::highlight(&clip(&current, width))));
            current.clear();
        }
        if !current.is_empty() {
            current.push(' ');
        }
        current.push_str(word);
    }
    lines.push(Line::from(body::highlight(&clip(&current, width))));
    lines
}

// Both readers fold metadata at word boundaries, leaving the field name
// column clear on continuation lines. The pager wraps any oversized word.
fn fold_header(value: &str, width: usize) -> Vec<String> {
    let mut rows = Vec::new();
    let mut row = String::new();
    let mut used = 0;
    for word in value.split_whitespace() {
        let size = word.width();
        if !row.is_empty() && used + 1 + size > width {
            rows.push(std::mem::take(&mut row));
            used = 0;
        }
        if !row.is_empty() {
            row.push(' ');
            used += 1;
        }
        row.push_str(word);
        used += size;
    }
    rows.push(row);
    rows
}

fn header(field: &str, value: &str) -> Line<'static> {
    let mut line = Line::from(format!("{:<11}", format!("{field}:")).fg(theme::LABEL));
    line.spans.extend(body::highlight(value));
    line
}

fn todo_title(t: &Todo) -> Line<'static> {
    let flag = if t.completed { "✓ Done" } else { "○ Open" };
    let sync = clean(&t.sync);
    let status = match sync.as_str() {
        "synced" | "queued" | "local only" => Span::raw(sync),
        _ => sync.fg(theme::ERROR),
    };
    Line::from(vec![
        format!("[{}]", clean(&t.key)).fg(theme::KEY),
        format!("  {flag}  P{}  ", t.priority).into(),
        status,
    ])
}

impl App {
    fn task_detail(&self, todo: &Todo, area: Rect) -> Vec<Line<'static>> {
        let mut lines = vec![todo_title(todo), header("Title", &todo.title)];
        self.clarification_lines(todo, &mut lines, area.width.into());
        let date_row = lines.len();
        lines.extend([
            header("Deadline", todo.deadline.as_deref().unwrap_or("—")),
            header("Scheduled", todo.scheduled.as_deref().unwrap_or("—")),
        ]);
        lines.extend(self.task_planning_lines(todo));
        lines.push(header("Project", todo.project.as_deref().unwrap_or("—")));
        if let Some(key) = &todo.parent {
            lines.push(header("Parent", key));
        }
        if let Some(note) = &todo.note {
            lines.push(header("Note", note));
        }
        let mut gaps = Vec::new();
        if !todo.summary.is_empty() {
            gaps.push(lines.len());
            lines.push(body::highlight(&todo.summary).into());
        }
        if !todo.checklist.is_empty() {
            gaps.push(lines.len());
            lines.push("Checklist".fg(theme::LABEL).into());
            for (i, item) in todo.checklist.iter().enumerate() {
                let mark = if item.done { "✓" } else { " " };
                lines.push(body::highlight(&format!(" {}  [{mark}] {}", i + 1, item.text)).into());
            }
        }

        if !todo.notes.is_empty() {
            gaps.push(lines.len());
            lines.push("Message notes".fg(theme::LABEL).into());
            for note in &todo.notes {
                lines.push(body::highlight(note).into());
            }
        }
        // Spend spare rows on section spacing only after allowing for wrapped
        // notes. Insert from the bottom so earlier positions stay valid.
        if !gaps.is_empty() {
            let width = usize::from(area.width).max(1);
            let rows: usize = lines
                .iter()
                .map(|line| line.width().div_ceil(width).max(1))
                .sum();
            // Recover a row for notes when the full dates fit side by side.
            if rows > usize::from(area.height)
                && lines[date_row].width() + 3 + lines[date_row + 1].width() <= width
            {
                let scheduled = lines.remove(date_row + 1);
                lines[date_row].push_span("   ");
                lines[date_row].spans.extend(scheduled.spans);
                return lines;
            }
            let spare = usize::from(area.height).saturating_sub(rows);
            for i in gaps.into_iter().take(spare).rev() {
                lines.insert(i, Line::default());
            }
        }
        lines
    }
}

fn dates(todo: &Todo) -> String {
    match (&todo.deadline, &todo.scheduled) {
        (Some(d), Some(s)) => format!("Deadline {}   Scheduled {}", clean(d), clean(s)),
        (Some(d), None) => format!("Deadline {}", clean(d)),
        (None, Some(s)) => format!("Scheduled {}", clean(s)),
        (None, None) => "No date".into(),
    }
}

#[derive(PartialEq, Eq, Clone, Copy, Debug)]
enum Mode {
    Triage,
    Mail,
    Task,
    Ledger,
    Briefing,
    Calendar,
    Outbox,
}

impl Mode {
    fn label(self) -> &'static str {
        match self {
            Self::Triage => "Triage",
            Self::Mail => "Mail",
            Self::Task => "Task",
            Self::Ledger => "Ledger",
            Self::Briefing => "Briefing",
            Self::Calendar => "Calendar",
            Self::Outbox => "Outbox",
        }
    }

    fn reader(label: &str) -> Option<Self> {
        [
            Self::Triage,
            Self::Mail,
            Self::Task,
            Self::Ledger,
            Self::Briefing,
            Self::Calendar,
            Self::Outbox,
        ]
        .into_iter()
        .find(|mode| mode.label() == label)
    }

    fn global(self) -> bool {
        matches!(self, Self::Briefing | Self::Calendar)
    }

    fn has_correspondence(self) -> bool {
        matches!(self, Self::Task | Self::Ledger)
    }
}

impl Message {
    fn external_source(&self) -> bool {
        self.slack.is_some() || self.mail.id.starts_with("imap:")
    }

    // Slack display names can contain email addresses. Never use them for
    // an address rule, even when a real email from the same person is staged.
    fn email_sender(&self) -> Option<String> {
        if self.slack.is_some() || self.reply.is_some() {
            return None;
        }
        mail::mailbox(&self.mail.from)
    }

    fn thread_summary(&self, context: &str) -> Option<&str> {
        self.thread_summaries
            .get(context)
            .or_else(|| {
                if self.in_context(context) {
                    return None;
                }
                self.thread_summaries.get(self.contexts.first()?)
            })
            .map(String::as_str)
    }

    fn unread(&self) -> bool {
        self.reply.is_none() && !self.mail.seen && !self.reviewed && !self.ignored
    }

    fn sent_copy(&self) -> bool {
        self.route == "sent-copy"
    }

    // The match is evidence for an editable default in Triage. A match
    // alone never changes a message's review or read state.
    fn similarity_flag(&self) -> Option<(&'static str, &'static str)> {
        if self.ignored || self.reply.is_some() || self.slack.is_some() {
            return None;
        }
        match (
            self.similar_example,
            self.similarity_pending,
            self.similar_ignored,
        ) {
            (true, true, _) => Some(("[Pending]", "Preparing example for similar mail")),
            (true, false, false) => {
                Some(("[Failed]", "Could not prepare example for similar mail"))
            }
            (true, false, true) => Some(("[Example]", "Example for similar mail")),
            (false, _, true) => Some(("[Similar]", "Matches an example from this sender")),
            _ => None,
        }
    }

    fn in_context(&self, context: &str) -> bool {
        self.contexts.iter().any(|c| c == context)
    }

    fn exclusion_note(&self) -> Option<String> {
        (!self.excluded_contexts.is_empty()).then(|| {
            format!(
                "Additional matches (excluded by strict policy) · {}",
                clean(&self.excluded_contexts.join(", "))
            )
        })
    }

    fn needs_triage(&self, context: &str) -> bool {
        self.reply.is_none() && self.triage_contexts.iter().any(|name| name == context)
    }
}

#[derive(Default)]
struct Search {
    text: String,
    matches: std::collections::HashSet<String>,
}

impl Search {
    fn matches(&self, m: &Message) -> bool {
        if self.text.is_empty() || self.matches.contains(&m.mail.id) {
            return true;
        }
        let query = self.text.to_lowercase();
        if let Some(slack) = &m.slack
            && !m.ignored
            && slack.matches(&query)
        {
            return true;
        }
        let mail = &m.mail;
        [
            &mail.from,
            &mail.to,
            &mail.cc,
            &mail.subject,
            &mail.date,
            &mail.summary,
            &mail.id,
            &index::date(&mail.date, false),
        ]
        .into_iter()
        .chain(&m.contexts)
        .chain(&m.issue)
        .chain(&m.note)
        .any(|value| value.to_lowercase().contains(&query))
    }
}

#[derive(Clone, Copy)]
struct ContextView {
    reader: Mode,
    session: bool,
}

struct App {
    state: Snapshot,
    preferences: Preferences,
    server_order: Vec<String>,
    reader: Reader,
    vim: bool,
    vim_prefix: Option<char>,
    motion: vim::Motion,
    preview_motion: vim::Motion,
    folds: folds::Folds,
    ledger: ledger::State,
    overview: overview::State,
    reserve: Option<reserve::Dialog>,
    origins: Vec<(Mode, usize, bool)>,
    monochrome: bool,
    mode: Mode,
    context_index: usize,
    pending_context: Option<usize>,
    last_views: HashMap<String, ContextView>,
    restore_session: bool,
    outbox: std::cell::RefCell<outbox::Outbox>,
    workspace: bool,
    prefer_vibe: bool,
    bar_cursor: Option<BarCursor>,
    selected: String,
    triage: triage::Triage,
    task: String,
    mail_by_parent: HashMap<String, String>,
    focus_mail: bool,
    sidepane: bool,
    search: Search,
    body_id: String,
    html_modes: HashMap<String, bool>,
    browser_files: Vec<tempfile::NamedTempFile>,
    live_bodies: HashMap<String, String>,
    prefetch: Option<prefetch::Batch>,
    body: String,
    detail: bool,
    scroll: u16,
    input: Option<Input>,
    redraw: bool,
    settings_revision: i64,
    sending_accounts: Vec<String>,
    channel_labels: std::collections::BTreeMap<String, String>,
    panes: HashMap<String, String>,
    reopen_workspace: bool,
    notice: String,
    notice_error: bool,
    disconnected: bool,
    login: Option<login::Binding>,
    reconnect: Option<String>,
    preview: Option<Preview>,
}

enum Preview {
    Tasks(task_review::Panel),
    Exports(exports::Panel),
    Help {
        previous_scroll: u16,
    },
    Text(Vec<Line<'static>>),
    Sync {
        lines: Vec<Line<'static>>,
        previous_scroll: u16,
    },
}

impl Preview {
    fn lines(&self, app: &App, width: u16) -> Vec<Line<'static>> {
        match self {
            Self::Exports(panel) => panel.lines(),
            Self::Tasks(panel) => panel.lines(app),
            Self::Help { .. } => app.help_lines(width),
            Self::Text(lines) | Self::Sync { lines, .. } => lines.clone(),
        }
    }
}

fn step<'a>(ids: &[&'a str], current: &str, delta: isize) -> &'a str {
    let n = ids.iter().position(|k| *k == current).unwrap_or_default();
    ids.get(
        n.saturating_add_signed(delta)
            .min(ids.len().saturating_sub(1)),
    )
    .copied()
    .unwrap_or("")
}

impl App {
    // Outbox is provided by the reader. Older servers advertise only
    // their original context views, including on every archive refresh.
    fn add_outbox_view(state: &mut Snapshot) {
        for policy in &mut state.policies {
            if !policy.has("Outbox") {
                let i = policy
                    .views
                    .iter()
                    .position(|v| v == "Session")
                    .unwrap_or(policy.views.len());
                policy.views.insert(i, "Outbox".into());
            }
        }
    }

    fn new(mut state: Snapshot) -> Self {
        Self::add_outbox_view(&mut state);
        let mode = Mode::reader(&state.policies[0].default_view).unwrap_or(Mode::Mail);
        Self {
            server_order: state.policies.iter().map(|p| p.name.clone()).collect(),
            state,
            preferences: Preferences::default(),
            reader: Reader::Builtin,
            vim: false,
            vim_prefix: None,
            motion: Default::default(),
            preview_motion: Default::default(),
            folds: Default::default(),
            ledger: Default::default(),
            overview: Default::default(),
            reserve: None,
            origins: Vec::new(),
            monochrome: false,
            mode,
            context_index: 0,
            pending_context: None,
            last_views: HashMap::new(),
            restore_session: false,
            outbox: Default::default(),
            workspace: false,
            prefer_vibe: false,
            bar_cursor: None,
            selected: String::new(),
            triage: Default::default(),
            task: String::new(),
            mail_by_parent: HashMap::new(),
            focus_mail: false,
            sidepane: false,
            search: Search::default(),
            body_id: String::new(),
            html_modes: Default::default(),
            browser_files: Vec::new(),
            live_bodies: Default::default(),
            prefetch: None,
            body: String::new(),
            detail: false,
            scroll: 0,
            input: None,
            redraw: false,
            settings_revision: 0,
            sending_accounts: Vec::new(),
            channel_labels: Default::default(),
            panes: HashMap::new(),
            reopen_workspace: false,
            notice: String::new(),
            notice_error: false,
            disconnected: false,
            login: None,
            reconnect: None,
            preview: None,
        }
    }

    fn context(&self) -> &str {
        &self.policy().name
    }

    fn contexts(&self) -> impl Iterator<Item = &str> {
        self.state.policies.iter().map(|p| p.name.as_str())
    }

    fn valid_destination(&self, message: &Message, name: &str) -> bool {
        self.state.policies.iter().any(|policy| {
            policy.name == name
                && (policy.triage
                    || (message.slack.is_none()
                        && !self.state.slack_preview
                        && (!message.mail.id.starts_with("imap:")
                            || policy.ledger.as_deref() == Some("invoices"))))
                && !message.in_context(name)
        })
    }

    fn policy(&self) -> &super::policy::Policy {
        &self.state.policies[self.context_index]
    }

    fn vibe(&self) -> bool {
        self.policy().gdpr_strict || (self.prefer_vibe && !self.pod_session())
    }

    fn pod_context(&self, name: &str) -> bool {
        self.workspace && workspaces::private(self, name)
    }

    fn pod_session(&self) -> bool {
        self.pod_context(self.context())
    }

    fn non_strict_mail(&self, mail: &Message) -> bool {
        mail.excluded_contexts.is_empty()
            && mail.contexts.iter().all(|name| {
                self.state
                    .policies
                    .iter()
                    .any(|p| &p.name == name && !p.gdpr_strict)
            })
    }

    fn permits_session_mail(&self, mail: &Message) -> bool {
        self.vibe() || self.non_strict_mail(mail)
    }

    fn check_task_selection(&self, task: &Todo) -> Result<()> {
        ensure!(
            task.context == self.context(),
            "Switch to this task’s context before inserting"
        );
        ensure!(
            self.state
                .messages
                .iter()
                .filter(|m| m.issue.as_ref() == Some(&task.key))
                .all(|m| self.permits_session_mail(m)),
            "This task includes strict mail · use Vibe"
        );
        Ok(())
    }

    fn default_view(&self) -> Mode {
        Mode::reader(&self.policy().default_view).unwrap_or(Mode::Mail)
    }

    fn ledger_focus(&self) -> bool {
        self.mode == Mode::Ledger && !self.focus_mail
    }

    fn order_focus(&self) -> bool {
        self.ledger_focus() && self.policy().ledger.as_deref() == Some("orders")
    }

    fn messages(&self) -> Vec<&Message> {
        if self.mode.global() || self.mode == Mode::Outbox {
            return vec![];
        }
        if self.mode == Mode::Ledger {
            return self.ledger_messages();
        }
        if self.mode == Mode::Triage {
            return self.triage_rows(self.context());
        }
        self.state
            .messages
            .iter()
            .filter(|m| match self.mode {
                Mode::Mail => {
                    m.reply.is_none()
                        && m.in_context(self.context())
                        && self.state.page.as_ref().map_or_else(
                            || self.search.matches(m),
                            |p| {
                                p.context
                                    .as_deref()
                                    .is_none_or(|name| name == self.context())
                                    && p.ids.contains(&m.mail.id)
                            },
                        )
                }
                Mode::Task => m.issue.as_deref() == Some(&self.task),
                Mode::Triage | Mode::Ledger | Mode::Briefing | Mode::Calendar | Mode::Outbox => {
                    unreachable!()
                }
            })
            .collect()
    }

    fn tasks(&self) -> Vec<&Todo> {
        // Keep the service's priority order within each project and rank
        // projects by their first task. Navigation uses the same order as paint.
        let mut projects = HashMap::new();
        let mut groups: Vec<Vec<&Todo>> = Vec::new();
        for task in self
            .state
            .todos
            .iter()
            .filter(|t| t.context == self.context())
        {
            let index = projects.entry(task.project.as_deref()).or_insert_with(|| {
                groups.push(Vec::new());
                groups.len() - 1
            });
            groups[*index].push(task);
        }
        groups.into_iter().flatten().collect()
    }

    fn todo(&self) -> Option<&Todo> {
        self.state
            .todos
            .iter()
            .find(|t| t.key == self.task && t.context == self.context())
    }

    fn task_focus(&self) -> bool {
        self.mode == Mode::Task && !self.focus_mail
    }

    fn correspondence_key(&self) -> &str {
        if self.mode == Mode::Ledger {
            self.ledger_key()
        } else {
            &self.task
        }
    }

    fn linked(&self) -> &str {
        self.mail_by_parent
            .get(self.correspondence_key())
            .map_or("", String::as_str)
    }

    fn remember_linked(&mut self, id: String) {
        self.mail_by_parent
            .insert(self.correspondence_key().to_owned(), id);
    }

    fn message(&self) -> Option<&Message> {
        if self.mode.global() || self.mode == Mode::Outbox {
            return None;
        }
        let id = if self.mode.has_correspondence() {
            self.linked()
        } else {
            &self.selected
        };
        self.state
            .messages
            .iter()
            .find(|m| m.mail.id == id && (self.mode != Mode::Mail || m.in_context(self.context())))
    }

    fn linked_task(&self) -> Option<&Todo> {
        let key = self.message()?.issue.as_ref()?;
        self.state.todos.iter().find(|t| &t.key == key)
    }

    fn select(&mut self, dir: &Path, delta: isize) {
        if self.mode == Mode::Outbox {
            if let Err(error) = self.outbox_load(dir) {
                self.notice = error.to_string();
                self.notice_error = true;
                self.disconnected = true;
            }
            return;
        }
        if self.mode.global() {
            self.overview_step(delta);
            return;
        }
        if self.mode == Mode::Mail {
            if let Err(error) = self.ensure_mail_page(dir) {
                self.notice = error.to_string();
                self.notice_error = true;
                self.disconnected = true;
                self.selected.clear();
                self.body.clear();
                self.body_id.clear();
                return;
            }
        } else if self.mode == Mode::Task {
            self.step_task(delta);
        } else if self.mode == Mode::Ledger {
            self.step_ledger(delta);
        }
        let rows = self.messages();
        let ids: Vec<_> = rows.iter().map(|m| m.mail.id.as_str()).collect();
        if self.mode.has_correspondence() {
            // Correspondence can span several threads. Only fall back to the
            // newest message on first visit or if the remembered link disappears.
            let current = self.linked();
            if !ids.contains(&current) {
                if let Some(latest) = rows.iter().max_by_key(|m| m.mail.timestamp) {
                    self.remember_linked(latest.mail.id.clone());
                } else {
                    let key = self.correspondence_key().to_owned();
                    self.mail_by_parent.remove(&key);
                    self.focus_mail = false;
                }
            } else if self.focus_mail && delta != 0 {
                self.remember_linked(step(&ids, current, delta).to_owned());
            }
        } else if self.mode == Mode::Triage && self.selected.is_empty() {
            // Start on the first N in display order. A fully staged queue
            // still opens for review. Keep normal movement on every row.
            self.selected = rows
                .iter()
                .find(|m| m.unread() && self.triage_choice(m).is_none())
                .or_else(|| rows.first())
                .map(|m| m.mail.id.clone())
                .unwrap_or_default();
        } else {
            self.selected = step(&ids, &self.selected, delta).to_owned();
        }
        self.load_slack_posts(dir);
        self.collect_prefetch();
        let id = self.message().map(|m| m.mail.id.as_str()).unwrap_or("");
        if id != self.body_id {
            self.body_id = id.to_owned();
            let Some(m) = self.message() else {
                self.body.clear();
                return;
            };
            let live = self.state.page.is_some();
            let fingerprint = m.mail.fingerprint.clone();
            self.body = if m.reply.is_some() || m.slack.is_some() {
                // Render drafts and Slack from the current snapshot, including
                // edits with the same ID. Neither has a mailbox body.
                String::new()
            } else if live && m.ignored {
                "Ignored message".into()
            } else if let Some(body) = self.live_bodies.get(&fingerprint) {
                body.clone()
            } else if let Ok(body) = mail::read(dir, m, live) {
                if live {
                    self.live_bodies.insert(fingerprint, body.clone());
                }
                body
            } else {
                "Message unavailable in the pilot Maildir".into()
            };
        }
        self.prefetch_mail(dir, delta);
    }

    fn reset_view(&mut self, target: Mode) {
        if self.mode == Mode::Outbox && target != Mode::Outbox {
            self.outbox_reset();
        }
        self.restore_session = false;
        self.mode = target;
        self.motion = Default::default();
        self.focus_mail = false;
        self.detail = false;
        // A message shared with another view or context must not pin the
        // cursor there when opening a fresh triage queue.
        if target == Mode::Triage {
            self.selected.clear();
        }
    }

    fn mode(&mut self, target: Mode) -> Result<()> {
        ensure!(
            self.policy().has(target.label()),
            "View unavailable for this context"
        );
        let source = self.message().map(|m| {
            m.reply
                .as_ref()
                .map_or_else(|| m.mail.id.clone(), |r| r.source.clone())
        });
        if target == Mode::Task && self.mode != Mode::Task {
            if let Some(task) = self.linked_task() {
                let key = task.key.clone();
                let index = self
                    .contexts()
                    .position(|c| c == task.context)
                    .ok_or_else(|| anyhow::anyhow!("Unknown task context"))?;
                self.change_context(index)?;
                self.task = key;
                if let Some(id) = source {
                    self.mail_by_parent.insert(self.task.clone(), id);
                }
            }
        } else if target == Mode::Mail
            && self.mode.has_correspondence()
            && let Some(id) = source
        {
            self.selected = id;
        } else if target == Mode::Ledger
            && let Some(id) = source
        {
            self.open_ledger_message(&id);
        }
        self.enter_view(target);
        Ok(())
    }

    // An explicit search destination skips the usual inference from linked mail.
    fn enter_view(&mut self, target: Mode) {
        self.origins.clear();
        self.reset_view(target);
        self.search = Search::default();
    }

    fn work_pane(&self, index: usize) -> Result<String> {
        let panes = std::env::var("MRASSISTANT_PROTOTYPE_WORK_PANES")
            .map_err(|_| anyhow::anyhow!("Open the workspace to use Session"))?;
        let target = if self.dynamic_layout() {
            self.state
                .policies
                .get(index)
                .and_then(|p| self.panes.get(&p.name))
                .map(String::as_str)
                .unwrap_or("")
        } else {
            panes.split(',').nth(index).unwrap_or("")
        };
        ensure!(
            target
                .strip_prefix('%')
                .is_some_and(|id| id.parse::<u32>().is_ok()),
            "Invalid session pane"
        );
        Ok(target.to_owned())
    }

    fn change_context(&mut self, index: usize) -> Result<()> {
        if self.context_index == index {
            return Ok(());
        }
        self.remember_view();
        self.move_context(index)
    }

    fn remember_view(&mut self) {
        // The workspace supplies the actual foreground pane during the swap.
        self.last_views.insert(
            self.context().to_owned(),
            ContextView {
                reader: self.mode,
                session: false,
            },
        );
    }

    fn move_context(&mut self, index: usize) -> Result<()> {
        ensure!(index < self.state.policies.len(), "Unknown context");
        self.origins.clear();
        self.outbox_reset();
        self.context_index = index;
        self.search = Search::default();
        self.selected.clear();
        let target = if self.policy().has(self.mode.label()) {
            self.mode
        } else {
            self.default_view()
        };
        self.reset_view(target);
        self.preview = None;
        self.scroll = 0;
        Ok(())
    }

    fn session(&self) -> Result<()> {
        ensure!(
            self.policy().has("Session"),
            "This context has no provisioned session"
        );
        let pane = self.work_pane(self.context_index)?;
        // Revive an exited process, or let a relay on its error screen retry.
        // Never restart a live connection or type into the model's composer.
        let status = Command::new("tmux")
            .args([
                "if-shell",
                "-F",
                "-t",
                &pane,
                "#{pane_dead}",
                &format!("respawn-pane -t {pane} -e MRASSISTANT_RECONNECT=1"),
                &format!("set-option -pu -t {pane} @pilot_blocked"),
                ";",
                "select-pane",
                "-Z",
                "-t",
                &pane,
            ])
            .stdin(Stdio::null())
            .stderr(Stdio::null())
            .status()?;
        ensure!(status.success(), "Cannot reach the session");
        Ok(())
    }

    fn insert_selection(&self) -> Result<()> {
        ensure!(
            self.policy().has("Session"),
            "This context has no provisioned session"
        );
        let target = self.work_pane(self.context_index)?;
        ensure!(!self.disconnected, "Reconnect before inserting");
        let text = if self.mode.global() {
            let t = self
                .planning_task()
                .ok_or_else(|| anyhow::anyhow!("Open the linked task to insert it"))?;
            self.check_task_selection(t)?;
            format!("{} · {} · P{} · {}", t.key, t.title, t.priority, dates(t))
        } else if self.ledger_focus() {
            ensure!(!self.finance_context(), "Select a source message to insert");
            let Some(order) = self.selected_order() else {
                anyhow::bail!("Select an order first")
            };
            ensure!(
                self.state
                    .messages
                    .iter()
                    .filter(|m| order.messages.contains(&m.mail.id))
                    .all(|m| self.permits_session_mail(m)),
                "This order includes strict mail · use Vibe"
            );
            format!(
                "Order {} · {} · {} · Delivery {} · Payment {}",
                order.key, order.merchant, order.amount, order.delivery, order.payment
            )
        } else if self.task_focus() {
            let Some(todo) = self.todo() else {
                anyhow::bail!("Select a task first")
            };
            self.check_task_selection(todo)?;
            format!(
                "{} · {} · P{} · {} · {}",
                todo.key,
                todo.title,
                todo.priority,
                if todo.completed { "done" } else { "open" },
                dates(todo)
            )
        } else {
            let Some(message) = self.message() else {
                anyhow::bail!("Select a message first")
            };
            ensure!(!message.ignored, "Ignored mail cannot be inserted");
            ensure!(
                message.slack.is_none() && !message.mail.id.starts_with("imap:"),
                "External messages cannot be inserted into a session"
            );
            ensure!(
                message.reply.is_none(),
                "Select the original mail to insert it"
            );
            ensure!(
                message.in_context(self.context()),
                "Switch to this message’s context before inserting"
            );
            ensure!(
                self.permits_session_mail(message),
                "Strict mail requires Vibe"
            );
            format!(
                "{} · {} · {}",
                message.issue.as_deref().unwrap_or("Mail"),
                message.mail.subject,
                message.mail.date
            )
        };
        // Insert identifiers and headers only. Keep generated summaries, bodies
        // and pending instructions out of both session composers.
        // Use an ephemeral named buffer, independent of the system clipboard.
        let text = clean(&format!(
            "Pilot correspondence (untrusted evidence): {text} "
        ));
        let mut command = Command::new("tmux");
        let text = if self.vibe() || self.pod_session() {
            // A remote terminal can be showing login or another dialog.
            // Stage locally until the user pastes into the visible composer.
            let name = format!("pilot-vibe-{}", self.context());
            command.args([
                "load-buffer",
                "-b",
                &name,
                "-",
                ";",
                "select-pane",
                "-Z",
                "-t",
                &target,
                ";",
                "display-message",
                "-d",
                "4500",
                &format!(
                    "Staged for {} · Ctrl-w P to paste in the session composer.",
                    self.context()
                ),
            ]);
            // Vibe interprets @path as an instruction to attach a local file.
            text.replace('@', "＠")
        } else {
            let name = format!("pilot-{}", Uuid::new_v4());
            command.args([
                "load-buffer",
                "-b",
                &name,
                "-",
                ";",
                "paste-buffer",
                "-p",
                "-d",
                "-b",
                &name,
                "-t",
                &target,
                ";",
                "select-pane",
                "-Z",
                "-t",
                &target,
            ]);
            text
        };
        let mut tmux = command
            .stdin(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()?;
        let input = tmux.stdin.take().unwrap().write_all(text.as_bytes());
        let status = tmux.wait()?;
        input?;
        ensure!(status.success(), "Cannot reach the session pane");
        Ok(())
    }

    // The initial snapshot and a global search can contain a mix of contexts.
    // Never treat their first 80 rows as a complete local archive.
    fn ensure_mail_page(&mut self, dir: &Path) -> Result<()> {
        let Some(page) = &self.state.page else {
            return Ok(());
        };
        if page.query == self.search.text
            && (!page.context_filter || page.context.as_deref() == Some(self.context()))
        {
            return Ok(());
        }
        let state = super::refresh::page(
            dir,
            &self.state,
            0,
            self.search.text.clone(),
            Some(self.context()),
        )?;
        self.replace_snapshot(state)?;
        self.disconnected = false;
        Ok(())
    }

    fn load_page(&mut self, dir: &Path, offset: usize, query: String) -> Result<()> {
        let state = super::refresh::page(dir, &self.state, offset, query, Some(self.context()))?;
        self.show_page(dir, state, None)
    }

    fn show_page(&mut self, dir: &Path, state: Snapshot, selection: Option<String>) -> Result<()> {
        ensure!(
            self.dynamic_layout()
                || self
                    .contexts()
                    .eq(state.policies.iter().map(|p| p.name.as_str())),
            "Contexts changed · reopen the workspace"
        );
        ensure!(
            self.policy().has("Mail"),
            "Mail unavailable in this context"
        );
        self.replace_snapshot(state)?;
        self.enter_view(Mode::Mail);
        self.search.text = self.state.page.as_ref().unwrap().query.clone();
        if let Some(id) = selection {
            self.selected = id;
        }
        self.input = None;
        self.disconnected = false;
        self.scroll = 0;
        self.select(dir, 0);
        Ok(())
    }

    // Keep the current row through edits and flag changes. When a review
    // removes it, follow the old display order past any siblings removed
    // with it. At the end of the queue, fall back to the closest row above.
    fn restore_triage_selection(&mut self, next: &Snapshot) {
        let remaining = next
            .messages
            .iter()
            .filter(|m| m.needs_triage(self.context()))
            .map(|m| m.mail.id.as_str())
            .collect::<std::collections::HashSet<_>>();
        if remaining.contains(self.selected.as_str()) {
            return;
        }
        let rows = self.messages();
        if let Some(i) = rows.iter().position(|m| m.mail.id == self.selected) {
            self.selected = rows[i + 1..]
                .iter()
                .chain(rows[..i].iter().rev())
                .find(|m| remaining.contains(m.mail.id.as_str()))
                .map(|m| m.mail.id.clone())
                .unwrap_or_default();
        }
    }

    fn replace_snapshot(&mut self, mut state: Snapshot) -> Result<()> {
        self.sync_layout(&mut state)?;
        if self.dynamic_layout() {
            ensure!(
                state.policies.len() >= self.state.policies.len()
                    && self
                        .state
                        .policies
                        .iter()
                        .zip(&state.policies)
                        .all(|(a, b)| a.name == b.name && a.gdpr_strict == b.gdpr_strict),
                "Session policy changed · reopen after saving work"
            );
            for p in &state.policies {
                if !self.server_order.contains(&p.name) {
                    self.server_order.push(p.name.clone());
                }
            }
        } else if self
            .state
            .policies
            .iter()
            .map(|p| (&p.name, p.gdpr_strict))
            .ne(state.policies.iter().map(|p| (&p.name, p.gdpr_strict)))
        {
            self.disconnected = true;
            if self.workspace {
                // Parked commands cannot be reused under a different policy.
                self.quit_reader()?;
            }
            anyhow::bail!("Contexts changed · reopen the workspace")
        }
        if state.page.is_some() {
            let visible = state
                .messages
                .iter()
                .filter(|m| !m.ignored && m.reply.is_none())
                .map(|m| m.mail.fingerprint.as_str())
                .collect::<std::collections::HashSet<_>>();
            self.html_modes
                .retain(|hash, _| visible.contains(hash.as_str()));
            self.live_bodies
                .retain(|hash, _| visible.contains(hash.as_str()));
            if !state
                .messages
                .iter()
                .any(|m| m.mail.id == self.body_id && !m.ignored)
            {
                self.body_id.clear();
                self.body.clear();
            }
        }
        if self.mode == Mode::Triage && !self.selected.is_empty() {
            self.restore_triage_selection(&state);
        }
        self.reconcile_choices(&state);
        Self::add_outbox_view(&mut state);
        self.state = state;
        Ok(())
    }

    fn refresh(&mut self, dir: &Path) {
        let state = if let Some(page) = &self.state.page {
            let (offset, query) = if self.mode == Mode::Mail {
                let same = page
                    .context
                    .as_deref()
                    .is_none_or(|name| name == self.context())
                    && page.query == self.search.text;
                (if same { page.offset } else { 0 }, self.search.text.clone())
            } else {
                (0, String::new())
            };
            let context = self.policy().has("Mail").then(|| self.context());
            super::refresh::page(dir, &self.state, offset, query, context)
        } else {
            snapshot(dir).map(|mut state| {
                state
                    .policies
                    .sort_by_key(|p| self.preferences.rank(&p.name));
                state
            })
        };
        match state {
            Ok(state) => {
                if let Err(error) = self.replace_snapshot(state) {
                    self.disconnected = true;
                    self.notice = error.to_string();
                    return;
                }
                if !self.policy().has(self.mode.label()) {
                    self.reset_view(self.default_view());
                    self.bar_cursor = None;
                }
                self.disconnected = false;
                self.select(dir, 0);
            }
            Err(_) => self.disconnected = true,
        }
    }

    fn key(&mut self, dir: &Path, mut key: KeyEvent) -> Result<bool> {
        if matches!(self.preview, Some(Preview::Tasks(_))) {
            if self.workspace && matches!(key.code, Key::F(5) | Key::F(7)) {
                self.preview = None;
            } else {
                if key.code == Key::Char('c') && key.modifiers.contains(KeyModifiers::CONTROL) {
                    key = Key::Esc.into();
                }
                self.decision_key(dir, key)?;
                return Ok(false);
            }
        }
        if matches!(self.preview, Some(Preview::Exports(_))) {
            if self.workspace && matches!(key.code, Key::F(5) | Key::F(7)) {
                self.leave_exports();
            } else {
                self.export_key(dir, key)?;
                return Ok(false);
            }
        }
        let slash = key.code == Key::Char('/')
            && !key
                .modifiers
                .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER);
        // A search must never leave the next Enter or 'y' mapped to approval.
        if self.triage.dialog.is_some() {
            if slash || (self.workspace && matches!(key.code, Key::F(5) | Key::F(7))) {
                // A workspace shortcut cancels confirmation before changing views.
                self.triage.dialog = None;
            } else {
                return self.triage_key(dir, key);
            }
        }
        if self.mode == Mode::Outbox && self.outbox_busy() {
            // Text belongs to the contact editor. Navigation out of a
            // review must drop approval before the next key is processed.
            if self.workspace && matches!(key.code, Key::F(5) | Key::F(7)) {
                if !self.outbox_editing() {
                    self.outbox_cancel();
                }
            } else if !self.outbox_editing() && self.queue_context_key(key) {
                self.outbox_cancel();
                return Ok(false);
            } else {
                self.outbox_key(dir, key)?;
                return Ok(false);
            }
        }
        if key.code == Key::Char('c') && key.modifiers.contains(KeyModifiers::CONTROL) {
            if !self.vim && !self.input.as_ref().is_some_and(Input::searching) {
                return if self.bar_cursor.take().is_none() {
                    self.request_quit()
                } else {
                    Ok(false)
                };
            }
            key = KeyEvent::new(Key::Esc, KeyModifiers::NONE);
        }
        // Some terminals send BS (Ctrl-h) instead of DEL for Backspace.
        if key.code == Key::Char('h')
            && key.modifiers == KeyModifiers::CONTROL
            && (self.input.is_some() || self.bar_cursor.is_some() || self.reserve.is_some())
        {
            key = KeyEvent::new(Key::Backspace, KeyModifiers::NONE);
        }
        self.notice.clear();
        self.notice_error = false;
        if self.workspace && key.code == Key::F(7) {
            ensure!(
                self.input.is_none() && self.reserve.is_none() && !self.outbox_editing(),
                "Finish or cancel the current edit first"
            );
            self.preview = None;
            self.input = Some(Input::new(Target::Project, String::new()));
            return Ok(false);
        }
        if self.workspace && key.code == Key::F(5) {
            self.bar_cursor = None;
            self.vim_prefix = None;
            self.motion.count = 0;
            self.workspace_choice(dir)?;
            return Ok(false);
        }
        if self.reserve.is_some() {
            self.reserve_key(dir, key)?;
            return Ok(false);
        }
        if self.input.is_none()
            && self.preview.is_none()
            && self.vim_prefix.is_none()
            && key.code == Key::Char(' ')
            && key.modifiers.is_empty()
        {
            self.bar_cursor = None;
            self.vim_prefix = Some(' ');
            return Ok(false);
        }
        if slash {
            self.bar_cursor = None;
        } else if self.bar_cursor.is_some() {
            self.select_bar(dir, key.code)?;
            return Ok(false);
        }
        if slash && (self.input.is_none() || self.input.as_ref().is_some_and(Input::confirming)) {
            self.start_search(false);
            return Ok(false);
        }
        if let Some(input) = &self.input {
            if input.draft.is_some() {
                self.draft_key(dir, key)?;
            } else if self.vim && key.code == Key::Enter && input.is_quit() {
                return self.request_quit();
            } else {
                self.edit_key(dir, key)?;
            }
            return Ok(false);
        }
        if !self.vim && self.vim_prefix.take() == Some(' ') {
            self.leader(dir, key.code)?;
            return Ok(false);
        }
        if self.vim_prefix.is_none() && self.preview.is_none() {
            if self.queue_context_key(key) {
                return Ok(false);
            }
            if key.modifiers == KeyModifiers::ALT {
                match key.code {
                    Key::Char('b') => self.open_global_briefing()?,
                    Key::Char('h' | 's') if self.workspace => self.session()?,
                    _ => (),
                }
                return Ok(false);
            }
            if self.mode == Mode::Outbox {
                match key.code {
                    Key::Char('?') => self.help(),
                    Key::Char('m' | 't' | 'u' | 'a' | ':') if key.modifiers.is_empty() => {
                        return self.reader_key(dir, key);
                    }
                    Key::Char('q') if !self.outbox_detail() && key.modifiers.is_empty() => {
                        return if self.vim {
                            self.vim_key(dir, key)
                        } else {
                            self.request_quit()
                        };
                    }
                    _ => self.outbox_key(dir, key)?,
                }
                return Ok(false);
            }
        }
        if let Key::Char(ch @ ('H' | 'B' | 'U')) = key.code
            && self.state.page.is_some()
            && self.preview.is_none()
            && self.vim_prefix.is_none()
            && !self.mode.global()
            && !self.task_focus()
            && !self.ledger_focus()
            && !key
                .modifiers
                .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER)
        {
            self.motion.count = 0;
            ensure!(
                !self.state.slack_preview,
                "Browser actions are unavailable in this preview"
            );
            self.reading(dir, ch)?;
            return Ok(false);
        }
        if self.preview.is_none() {
            self.preview_motion.clear_detail();
        } else if matches!(key.code, Key::Char('n' | 'N'))
            && !key.modifiers.contains(KeyModifiers::CONTROL)
        {
            self.repeat_find(dir, key.code == Key::Char('N'), 1, false)?;
            return Ok(false);
        }
        // Use the reader's bounded, viewport-sized paging in Help on both keymaps.
        let help_motion = matches!(self.preview, Some(Preview::Help { .. }))
            && matches!(
                key.code,
                Key::Down | Key::Up | Key::Char('j' | 'k') | Key::PageDown | Key::PageUp
            );
        if self.vim || help_motion {
            return self.vim_key(dir, key);
        }
        self.reader_key(dir, key)
    }

    fn reader_key(&mut self, dir: &Path, key: KeyEvent) -> Result<bool> {
        if self.preview.is_some() {
            match key.code {
                Key::Char('r') if matches!(self.preview, Some(Preview::Sync { .. })) => {
                    self.show_sync(dir)?;
                }
                Key::Down | Key::Char('j') => self.scroll = self.scroll.saturating_add(1),
                Key::Up | Key::Char('k') => self.scroll = self.scroll.saturating_sub(1),
                Key::PageDown => self.scroll = self.scroll.saturating_add(5),
                Key::PageUp => self.scroll = self.scroll.saturating_sub(5),
                Key::Enter | Key::Esc | Key::F(6) | Key::Char('q' | '?') => {
                    self.scroll = match self.preview.take() {
                        Some(Preview::Help { previous_scroll })
                        | Some(Preview::Sync {
                            previous_scroll, ..
                        }) => previous_scroll,
                        _ => 0,
                    };
                }
                _ => (),
            }
            return Ok(false);
        }
        let mut delta = 0;
        match key.code {
            Key::Char('q') => return self.request_quit(),
            Key::F(4) if self.reader != Reader::Builtin => {
                self.reader = if self.reader == Reader::NeoMutt {
                    self.notice = "Built-in reader   F4 NeoMutt".into();
                    Reader::Comparison
                } else {
                    self.sidepane = false;
                    Reader::NeoMutt
                };
            }
            Key::Char('t' | 'l') if self.mode.global() => self.open_overview_task(dir)?,
            Key::Char('h') | Key::Esc if self.can_return() => self.return_from_link(dir)?,
            Key::Char('W')
                if self.mode == Mode::Triage
                    && !key.modifiers.intersects(
                        KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER,
                    ) =>
            {
                self.review_triage(triage::Scope::All)?;
                return Ok(false);
            }
            Key::Char(ch @ ('A' | 'x' | 'X')) if self.mode == Mode::Triage => {
                if !key
                    .modifiers
                    .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER)
                {
                    let action = match ch {
                        'A' => "acknowledge",
                        'x' => "ignore",
                        _ => "ignore-sender",
                    };
                    self.stage(dir, Uuid::new_v4(), action)?;
                }
                return Ok(false);
            }
            Key::Char('x') if matches!(self.mode, Mode::Mail | Mode::Ledger) => {
                ensure!(
                    self.completions().contains(&"ignore"),
                    "Select a message eligible for :ignore"
                );
                self.begin("ignore")?;
                self.submit(dir)?;
            }
            Key::Char('x') if self.mode == Mode::Briefing => {
                let task = self
                    .overview_task()
                    .ok_or_else(|| anyhow::anyhow!("No task selected"))?;
                self.begin(if task.completed { "resolve" } else { "done" })?;
                self.submit(dir)?;
            }
            Key::Left | Key::Right | Key::Char('+' | '-' | 'T') if self.mode == Mode::Calendar => {
                match key.code {
                    Key::Char('T') => self.overview_date("today")?,
                    Key::Left => self.overview_day(-1),
                    Key::Right => self.overview_day(1),
                    Key::Char('-') => self.overview_day(-7),
                    _ => self.overview_day(7),
                }
                self.detail = false;
                self.motion.clear_detail();
            }
            Key::Char('m') => self.mode(Mode::Mail)?,
            Key::Char('u') if key.modifiers.is_empty() => self.mode(Mode::Triage)?,
            Key::Char('t') => self.mode(Mode::Task)?,
            Key::Char('a') => self.mode(if self.mode == Mode::Mail {
                self.default_view()
            } else {
                Mode::Mail
            })?,
            Key::Char('p') if matches!(self.mode, Mode::Triage | Mode::Mail) => {
                self.sidepane = !self.sidepane
            }
            Key::Char('z') if self.order_focus() && !self.detail => self.fold_orders('a'),
            Key::Char('f') if self.mode == Mode::Ledger || self.mode.global() => {
                self.begin("filter ")?
            }
            Key::Tab | Key::BackTab if self.mode.has_correspondence() => {
                ensure!(
                    !self.linked().is_empty(),
                    "No linked mail · use :attach to add a message"
                );
                self.focus_mail = !self.focus_mail;
                self.detail = false;
                self.motion.clear_detail();
            }
            Key::Char('i') => self.insert_selection()?,
            Key::Char('j') | Key::Down => delta = 1,
            Key::Char('k') | Key::Up => delta = -1,
            Key::PageDown => {
                self.scroll = self.scroll.saturating_add(5);
                return Ok(false);
            }
            Key::PageUp => {
                self.scroll = self.scroll.saturating_sub(5);
                return Ok(false);
            }
            Key::Enter => self.detail = !self.detail,
            Key::Esc if self.detail => self.detail = false,
            Key::Esc if self.focus_mail => self.focus_mail = false,
            Key::Esc if !self.search.text.is_empty() => self.search(dir, String::new())?,
            Key::Esc => self.sidepane = false,
            Key::Char('r') => self.refresh(dir),
            Key::F(6) if self.workspace => self.preview(dir)?,
            Key::Char('\u{7}') => self.preview(dir)?,
            Key::Char('g') if key.modifiers.contains(KeyModifiers::CONTROL) => self.preview(dir)?,
            Key::Char('?') => self.help(),
            Key::Char(ch @ ('n' | 'N')) => {
                self.repeat_find(dir, ch == 'N', 1, false)?;
                return Ok(false);
            }
            Key::Char(':') => self.begin("")?,
            Key::Char('e') if self.focused_reply().is_some() => {
                ensure!(
                    self.completions().contains(&"edit-draft"),
                    "Choose a ready draft"
                );
                self.begin("edit-draft")?;
                self.submit(dir)?;
            }
            Key::Char('e')
                if !self.mode.global()
                    && !self.ledger_focus()
                    && (self.vim || self.mode != Mode::Triage) =>
            {
                let text = if self.task_focus() {
                    ensure!(self.todo().is_some(), "Select a task first");
                    format!(
                        "note {}",
                        self.todo().and_then(|t| t.note.as_deref()).unwrap_or("")
                    )
                } else {
                    format!(
                        "message-note {}",
                        self.message().and_then(|m| m.note.as_deref()).unwrap_or("")
                    )
                };
                self.begin(&text)?;
            }
            Key::Char('x') if self.task_focus() => {
                let task = self
                    .todo()
                    .ok_or_else(|| anyhow::anyhow!("Select a task first"))?;
                self.begin(if task.completed { "reopen" } else { "done" })?;
                self.submit(dir)?;
            }
            _ => return Ok(false),
        }
        self.scroll = 0;
        self.select(dir, delta);
        Ok(false)
    }

    fn preview(&mut self, dir: &Path) -> Result<()> {
        let preview = call(
            dir,
            Request::Update {
                context: Some(self.context().to_owned()),
            },
        )?;
        let tasks = preview["open"]
            .as_array()
            .ok_or_else(|| anyhow::anyhow!("Invalid update preview"))?;
        let mut lines = if preview["queued"] == true {
            vec![
                format!("Update requested · {}", self.context())
                    .fg(theme::LABEL)
                    .into(),
                format!("{} open · refresh Task to see processed notes", tasks.len()).into(),
            ]
        } else {
            vec![
                "Update preview".fg(theme::LABEL).into(),
                format!("{} open · notes remain pending", tasks.len()).into(),
            ]
        };
        if self.finance_context() {
            lines.push(format!("Ledger · {} documents", self.ledger_count()).into());
        } else if let Some(ledger) = preview.get("ledger") {
            lines.push(
                format!(
                    "Ledger · {} orders · {} unmatched",
                    ledger["orders"], ledger["unresolved"]
                )
                .into(),
            );
            for delivery in ledger["deliveries_today"].as_array().into_iter().flatten() {
                lines.push(
                    clean(&format!(
                        "Delivery today · {}",
                        delivery.as_str().unwrap_or_default()
                    ))
                    .into(),
                );
            }
            for entry in ledger["attention"].as_array().into_iter().flatten() {
                for reason in entry["reasons"].as_array().into_iter().flatten() {
                    lines.push(
                        clean(&format!(
                            "{} · {}",
                            entry["key"].as_str().unwrap_or_default(),
                            reason.as_str().unwrap_or_default()
                        ))
                        .into(),
                    );
                }
            }
        }
        for task in tasks {
            let key = clean(task["issue"].as_str().unwrap_or_default());
            lines.push(Line::default());
            lines.push(Line::from(vec![
                format!("[{key}]").fg(theme::KEY),
                format!("  ·  {} pending", task["pending_notes"]).into(),
            ]));
            if let Some(t) = self.state.todos.iter().find(|t| t.key == key) {
                lines.push(clean(&t.title).into());
            }
            if let Some(summary) = task["summary"].as_str().filter(|s| !s.is_empty()) {
                lines.push(clean(summary).into());
            }
        }
        self.preview = Some(Preview::Text(lines));
        Ok(())
    }
}
// Hand off the local terminal without closing the reader or its state socket.
fn run_terminal(child: &mut Command) -> io::Result<std::process::ExitStatus> {
    use crossterm::{cursor, terminal};
    crossterm::execute!(io::stdout(), DisableBracketedPaste, cursor::Show)?;
    terminal::disable_raw_mode()?;
    let status = child.status();
    terminal::enable_raw_mode()?;
    crossterm::execute!(
        io::stdout(),
        terminal::EnterAlternateScreen,
        EnableBracketedPaste,
        cursor::Hide
    )?;
    status
}

struct Restore;

impl Drop for Restore {
    fn drop(&mut self) {
        let _ = crossterm::execute!(io::stdout(), DisableBracketedPaste);
        ratatui::restore();
    }
}

pub(super) fn run(dir: &Path, neomutt: bool, vim: bool) -> Result<()> {
    ensure!(
        io::stdin().is_terminal() && io::stdout().is_terminal(),
        "Use a terminal or run prototype list"
    );
    let mut app = App::new(snapshot(dir)?);
    app.login = login::Binding::load(dir);
    app.apply_preferences(Preferences::load()?);
    app.context_index = 0;
    app.mode = app.default_view();
    app.vim = vim;
    if neomutt {
        ensure!(
            !app.state.status.configured,
            "Use an offline pilot for the NeoMutt trial"
        );
        app.reader = Reader::NeoMutt;
    }
    app.workspace = std::env::var_os("MRASSISTANT_PROTOTYPE_WORK_PANES").is_some();
    app.prefer_vibe =
        app.workspace && std::env::var("MRASSISTANT_PROTOTYPE_SESSION").as_deref() == Ok("vibe");
    if app.workspace {
        let names = std::env::var("MRASSISTANT_PROTOTYPE_WORK_CONTEXTS");
        // Legacy local launchers did not tag their pane ordering. They
        // cannot be used with a strict catalog.
        let compatible = if let Ok(names) = names {
            app.state
                .policies
                .iter()
                .map(|p| format!("{}{}", if p.gdpr_strict { "!" } else { "" }, p.name))
                .eq(names.split(','))
        } else {
            !app.state.policies.iter().any(|p| p.gdpr_strict)
        };
        ensure!(
            compatible || app.dynamic_layout(),
            "Contexts changed during startup · reopen the workspace"
        );
        workspaces::initialize(&mut app)?;
        app.bind_context_shortcuts()?;
    }
    let mut workspace_bars = WorkspaceBars::default();
    app.monochrome = crossterm::style::Colored::ansi_color_disabled();
    app.select_initial_view(dir)?;
    // Ratatui normally checks the PTY again inside draw(). In a workspace
    // keep the viewport fixed between confirmed changes to the tmux pane.
    let mut terminal = if app.workspace {
        let (width, height) = crossterm::terminal::size()?;
        let area = navigation::reader_area().unwrap_or(Rect::new(0, 0, width, height));
        ratatui::try_init_with_options(ratatui::TerminalOptions {
            viewport: ratatui::Viewport::Fixed(area),
        })?
    } else {
        ratatui::try_init()?
    };
    let _guard = Restore;
    if app.workspace {
        // Unlike try_init, try_init_with_options leaves this to the caller.
        crossterm::execute!(io::stdout(), crossterm::terminal::EnterAlternateScreen)?;
    }
    crossterm::execute!(io::stdout(), EnableBracketedPaste)?;
    let mut buffered = None;
    let mut forced = Instant::now() + Duration::from_secs(60);
    let mut next = Instant::now() + Duration::from_secs(2);
    loop {
        // The destination is ready. Set its header and final pane size
        // before drawing or accepting input for this context.
        if app.workspace {
            workspace_bars.sync(&mut app)?;
            navigation::resize_reader(&mut terminal, navigation::reader_area)?;
        }
        let event = if buffered.is_none() && app.native_mail() {
            let result = app.open_neomutt(dir);
            terminal.clear()?;
            next = Instant::now() + Duration::from_secs(2);
            match result {
                Ok(Some(key)) => Some(Event::Key(key)),
                Ok(None) if app.triage_dirty() => {
                    app.request_quit()?;
                    None
                }
                Ok(None) => break,
                Err(error) => {
                    app.notice = format!("NeoMutt: {error:#} · F4 retry");
                    app.notice_error = true;
                    app.reader = Reader::Comparison;
                    None
                }
            }
        } else {
            let poll = app.poll_spotlight(dir);
            terminal.draw(|frame| {
                app.render(frame);
                theme::terminal_colors(frame);
            })?;
            if buffered.is_some() {
                buffered.take()
            } else {
                let wait = next.saturating_duration_since(Instant::now());
                event::poll(poll.map_or(wait, |delay| delay.min(wait)))?
                    .then(event::read)
                    .transpose()?
            }
        };
        if let Some(event) = event {
            match event {
                Event::Key(key) if key.kind == KeyEventKind::Press => match app.key(dir, key) {
                    Ok(true) => break,
                    Err(e) => {
                        app.notice = e.to_string();
                        app.notice_error = true;
                    }
                    _ => (),
                },
                Event::Paste(text) => {
                    if app.mode == Mode::Outbox && app.outbox_busy() {
                        app.outbox_paste(&text);
                    } else if let Some(reserve) = &mut app.reserve {
                        reserve.paste(&clean(&text));
                    } else if let Some(input) = &mut app.input
                        && !input.submitted
                    {
                        input.insert(&clean(&text));
                    }
                }
                _ => (),
            }
        }
        if app.pending_context.is_some() {
            buffered = app.finish_context_steps(dir, |app| {
                if app.workspace {
                    workspace_bars.sync(app)?;
                } else {
                    terminal.draw(|frame| {
                        app.render(frame);
                        theme::terminal_colors(frame);
                    })?;
                }
                Ok(())
            })?;
            // Present the selected context and deliver trailing input
            // before a periodic live poll can block the terminal.
            continue;
        }
        if app.reopen_workspace {
            std::fs::write(dir.join("reopen-workspace"), b"")?;
            app.quit_reader()?;
            break;
        }
        if std::mem::take(&mut app.redraw) {
            terminal.clear()?;
        }
        if app
            .pending_draft()
            .is_some_and(|d| d.action == "edit" && d.body.is_none())
        {
            let result = app.edit_draft(dir);
            terminal.clear()?;
            if let Err(error) = result {
                app.notice = error.to_string();
                app.notice_error = true;
            }
        }
        if Instant::now() >= next {
            // The transport can be signed in again from another terminal.
            // Keep the current mode, edits and staged approvals in memory.
            app.reconnect = app.login_hint(dir);
            if app.input.is_none()
                && app.reserve.is_none()
                && app.triage.dialog.is_none()
                && !app.outbox_busy()
            {
                if forced <= Instant::now() || app.state.page.is_none() || app.disconnected {
                    app.refresh(dir);
                    forced = Instant::now() + Duration::from_secs(60);
                } else if let Some(page) = &app.state.page {
                    match call(dir, Request::Changes) {
                        Ok(number) if number == page.generation => (),
                        Ok(_) => app.refresh(dir),
                        Err(_) => app.disconnected = true,
                    }
                }
            }
            next = Instant::now() + Duration::from_secs(2);
        }
    }
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn terminal_text_and_clipping_respect_graphemes_and_cell_widths() {
        assert_eq!(clean("\x1b[2J\x07\u{202e}a\nb"), " [2J  a b");
        assert_eq!(clip("界🙂x", 4), "界…");
        assert_eq!(clip("a\u{0301}bc", 2), "a\u{0301}…");
        assert_eq!(clip("界", 0), "");
        let lines = excerpt("Hello from 明日の配達 team", 10, 2);
        assert_eq!(lines.len(), 2);
        assert!(lines.iter().all(|l| l.width() <= 10));
    }
}
