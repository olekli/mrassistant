//! Graphite+ distinguishes the focused row, inactive selections and pane dividers.
use super::*;
use ratatui::widgets::{Block, Borders};

#[cfg(test)]
mod triage_tests;

pub(super) const MIN_MAIL_ROWS: u16 = 7;
const MIN_TASK_ROWS: u16 = 5;

fn margin(width: u16) -> u16 {
    match width {
        0..48 => 0,
        48..72 => 1,
        _ => 2,
    }
}

// Keep index, metadata and command strip aligned. Narrow splits get the
// full width, as does message text at the left edge of the screen.
pub(super) fn inset(area: Rect) -> Rect {
    let columns = margin(area.width);
    Rect::new(
        area.x + columns,
        area.y,
        area.width - 2 * columns,
        area.height,
    )
}

fn skip_top(area: Rect) -> Rect {
    Rect::new(
        area.x,
        area.y + 1,
        area.width,
        area.height.saturating_sub(1),
    )
}

pub(super) fn below_bar(area: Rect) -> Rect {
    if area.height >= 14 {
        skip_top(area)
    } else {
        area
    }
}

pub(super) fn reading_column(mut area: Rect) -> Rect {
    area.width = area.width.min(READING_COLUMNS);
    // Keep a real blank row outside the scrollable viewport, even when
    // a prompt, notice or linked task occupies the line below it.
    area.height = area.height.saturating_sub(1);
    area
}

pub(super) fn selection(monochrome: bool) -> Style {
    if monochrome {
        Style::new().reversed()
    } else {
        Style::new().fg(theme::MARK).bg(theme::FOCUS)
    }
}

pub(super) fn bar(monochrome: bool) -> Style {
    if monochrome {
        Style::new().bold()
    } else {
        Style::new().fg(theme::LABEL).bg(theme::DIVIDER).bold()
    }
}

// Keep short indexes stable as entries disappear while leaving room for the
// preview on small terminals. Only the list widget receives actual entries.
pub(super) fn index_rows(count: usize, available: u16, preferred: u16, minimum: u16) -> u16 {
    let floor = minimum.min(available.div_ceil(3));
    let capacity = preferred.max(floor).max(1);
    count.clamp(floor.into(), capacity.into()) as u16
}

// All our index entries are a single terminal row. Use the list's
// viewport offset so the focus mark scrolls with the actual selection.
pub(super) fn draw_index(
    mono: bool,
    frame: &mut Frame,
    area: Rect,
    list: List<'_>,
    position: Option<usize>,
    focused: bool,
) {
    let content = inset(area);
    let style = if focused {
        selection(mono)
    } else if mono {
        Style::new().reversed().dim()
    } else {
        Style::new().fg(theme::INK).bg(theme::SOFT)
    };
    let mut state = ListState::default().with_selected(position);
    frame.render_stateful_widget(list.highlight_style(style), content, &mut state);
    if content.x == area.x {
        return;
    }
    let Some(row) = state
        .selected()
        .and_then(|i| i.checked_sub(state.offset()))
        .filter(|&i| i < usize::from(area.height))
    else {
        return;
    };
    let y = area.y + row as u16;
    let buffer = frame.buffer_mut();
    buffer.set_style(Rect::new(area.x, y, area.width, 1), style);
    if focused {
        buffer[(area.x, y)].set_symbol("▌").set_fg(theme::KEY);
    }
}

// Share the index height and its non-scrolling spacer with the Outbox.
pub(super) fn mail_panes(area: Rect, count: usize, detail: bool) -> (Rect, Rect, Rect) {
    let compact = !detail && area.width < 78;
    let preferred = if compact {
        area.height.saturating_sub(10)
    } else {
        area.height / 3
    };
    let rows = if detail {
        0
    } else {
        index_rows(count + 1, area.height, preferred, MIN_MAIL_ROWS)
    };
    let [mut list, status, reader] = Layout::vertical([
        Constraint::Length(rows),
        Constraint::Length(1),
        Constraint::Min(0),
    ])
    .areas(area);

    if list.height > 1 {
        list.height -= 1;
    }
    (list, status, below_bar(reader))
}

pub(super) fn has_status_pane(area: Rect) -> bool {
    area.width >= 108 && area.height >= 8
}

// Called only when the message and a second pane both fit.
pub(super) fn status_pane(frame: &mut Frame, area: Rect) -> (Rect, Rect) {
    let [reader, gap, pane] = Layout::horizontal([
        Constraint::Length(READING_COLUMNS.min(area.width - 35)),
        Constraint::Length(3),
        Constraint::Min(0),
    ])
    .areas(area);
    let divider = Rect::new(gap.x + 1, gap.y + 1, 1, gap.height - 2);
    frame.render_widget(
        Block::default()
            .borders(Borders::LEFT)
            .border_style(theme::RULE),
        divider,
    );
    let mut pane = inset(pane);
    pane.width = pane.width.min(64);
    pane.height -= 1;
    (reader, pane)
}

// Keep whole shortcuts when a split or a resize narrows the reader.
pub(super) fn shortcuts<'a>(
    width: usize,
    first: &str,
    rest: impl IntoIterator<Item = &'a str>,
    tail: &str,
) -> Line<'static> {
    let mut line = first.to_owned();
    for key in rest {
        if line.width() + 3 + key.width() + tail.width() <= width {
            line.push_str("   ");
            line.push_str(key);
        }
    }
    line.push_str(tail);
    theme::hints(&line)
}

impl App {
    pub(super) fn live_notice(&self) -> String {
        let Some(live) = &self.state.status.live else {
            return String::new();
        };
        if let Some(problem) = self.state.status.reader_problem() {
            return problem.to_owned();
        }
        let mut pending = Vec::new();
        for (key, label) in [
            ("pending_flags", "IMAP"),
            ("unrouted", "routing"),
            ("held", "retrying"),
            ("pending_analysis", "analysis"),
        ] {
            if key == "pending_flags" && self.has_sync_details() {
                continue;
            }
            if let Some(n) = live[key].as_u64().filter(|n| *n > 0) {
                pending.push(format!("{n} {label}"));
            }
        }
        if live["contexts"][self.context()]["pending"] == true {
            pending.push("Context update queued".into());
        }
        pending.join("  ")
    }

    pub(super) fn selection(&self) -> Style {
        selection(self.monochrome)
    }

    pub(super) fn bar(&self) -> Style {
        bar(self.monochrome)
    }

    pub(super) fn draw_index(
        &self,
        frame: &mut Frame,
        area: Rect,
        list: List<'_>,
        position: Option<usize>,
        focused: bool,
    ) {
        draw_index(self.monochrome, frame, area, list, position, focused);
    }

    pub(super) fn status(
        &self,
        frame: &mut Frame,
        area: Rect,
        label: &str,
        position: Option<usize>,
        count: usize,
    ) {
        let status = &self.state.status;
        let mut left = format!(
            "  {label}  {}/{}",
            position.map(|n| n + 1).unwrap_or(0),
            count
        );
        if self.mode == Mode::Mail
            && !self.state.slack_preview
            && let Some(p) = &self.state.page
            && p.context.as_deref() == Some(self.context())
        {
            left = format!(
                "  {label}  {}/{}   :older / :newer",
                position.map(|i| i + 1 + p.offset).unwrap_or(0),
                p.total
            );
        }
        if self.mode == Mode::Mail && !self.search.text.is_empty() {
            left.push_str(&format!("  /{}", clip(&clean(&self.search.text), 25)));
        } else if self.mode == Mode::Triage {
            let chosen = self.triage_count();
            if chosen > 0 {
                let hint = format!("   {chosen} staged");
                if left.width() + hint.width() <= usize::from(area.width) {
                    left.push_str(&hint);
                }
            }
        } else if self.mode == Mode::Ledger && self.finance_context() {
            if self.ledger_filter() != "all" {
                left.push_str(&format!(
                    "  ·  {}  ·  {} total",
                    self.ledger_filter(),
                    self.ledger_count()
                ));
            }
        } else if self.mode == Mode::Ledger {
            if self.ledger_filter() != "orders" {
                left.push_str(&format!("  ·  {}", self.ledger_filter()));
            }
            let ledger = &self.state.ledger;
            left.push_str(&format!("  ·  {} attention", ledger.attention_count()));
            let unmatched = ledger.unmatched_count();
            if unmatched > 0 {
                left.push_str(&format!("  ·  {unmatched} unmatched"));
            }
        }
        let sync = if self.disconnected {
            "OFFLINE"
        } else if self.state.slack_preview {
            "Slack preview"
        } else if status.live.is_some() {
            "Live"
        } else if !status.configured {
            "Local only"
        } else if status.reader_problem().is_some() {
            "Sync error"
        } else if !status.automatic {
            "Manual sync"
        } else {
            "Todoist"
        };
        let mut fields = Vec::new();
        if status.pending > 0 {
            fields.push(format!("{} queued", status.pending));
        }
        if status.held > 0 {
            fields.push(format!("{} held", status.held));
        }
        fields.push(sync.into());
        let right = fields.join("  ");
        let gap = (area.width as usize)
            .saturating_sub(left.width() + right.width() + 2)
            .max(2);
        let summary = if self.disconnected || status.reader_problem().is_some() {
            right.fg(theme::ERROR)
        } else {
            right.fg(theme::INK)
        };
        let line = Line::from(vec![left.into(), " ".repeat(gap).into(), summary]);
        frame.render_widget(Paragraph::new(line).style(self.bar()), area);
    }

    pub(super) fn message_lines(&self, compact: bool, width: usize) -> Vec<Line<'static>> {
        let Some(m) = self.message() else {
            return vec![
                match self.mode {
                    Mode::Triage if self.state.slack_preview => {
                        "No messages to triage. Press a for history."
                    }
                    Mode::Triage => "No unread mail without a task. Press m for history.",
                    Mode::Mail if !self.search.text.is_empty() => {
                        "No matching messages. Esc clears the search."
                    }
                    Mode::Mail => "No messages.",
                    Mode::Outbox => "No outgoing messages.",
                    Mode::Task => "No linked messages. Use :attach to add one.",
                    Mode::Ledger if self.finance_context() => {
                        "No correspondence for this document."
                    }
                    Mode::Ledger => "No correspondence for this order.",
                    Mode::Briefing | Mode::Calendar => "Open the task to view its correspondence.",
                }
                .into(),
            ];
        };
        if let Some(reply) = &m.reply {
            return reply.lines(m, &reply.body);
        }
        if let Some(slack) = &m.slack {
            return slack.lines(m, compact, width, self.mode == Mode::Mail);
        }
        // Correspondence and compact panes already have their own inset.
        // A full message keeps only the metadata inset and the body flush left.
        let indent = if self.mode.has_correspondence() || compact {
            0
        } else {
            usize::from(margin(width as u16))
        };
        let mut lines = Vec::new();
        let mut field = |name: &str, value: &str| {
            if compact || width < 48 {
                lines.push(header(name, value));
                return;
            }
            for (i, row) in fold_header(value, width - indent - 11).iter().enumerate() {
                let label = if i == 0 {
                    format!("{name}:")
                } else {
                    String::new()
                };
                let mut line = Line::from(format!("{:indent$}{label:<11}", "").fg(theme::LABEL));
                line.spans.extend(body::highlight(row));
                lines.push(line);
            }
        };
        field("From", &m.mail.from);
        if !compact {
            field("To", &m.mail.to);
            if !m.mail.cc.trim().is_empty() {
                field("Cc", &m.mail.cc);
            }
            field("Date", &m.mail.date);
        }
        field("Subject", &m.mail.subject);
        if let Some((_, explanation)) = m.similarity_flag() {
            field("Trial", explanation);
        }
        if self.mode == Mode::Mail {
            field("Context", &m.contexts.join(", "));
        }
        if let Some(note) = m.exclusion_note() {
            field("Policy", &note);
        }
        if !m.ignored {
            for invoice in &m.mail.invoice_files {
                field("Invoice", &invoice.name);
            }
        }
        if let Some(note) = &m.note {
            field("Mail note", note);
        }
        if compact {
            lines.extend(excerpt(&m.mail.summary, width, 3));
            return lines;
        }
        if !m.ignored && !self.body.trim_start().starts_with(m.mail.summary.trim()) {
            field("Summary", &m.mail.summary);
        }
        if let Some(summary) = m.thread_summary(self.context()) {
            field("Thread", summary);
        } else if let Some(last) = self.latest_reply(m) {
            field(
                "Thread",
                &format!(
                    "Latest from {} · {}",
                    index::sender(&last.mail.from),
                    last.mail.summary
                ),
            );
        }
        let rule = " ".repeat(indent) + &"─".repeat(width - 2 * indent);
        lines.push(Line::from(rule).fg(theme::RULE));
        lines.extend(body::lines(&self.body));
        lines
    }

    fn latest_reply(&self, message: &Message) -> Option<&Message> {
        let in_ledger = self.ledger_mail_filter();
        self.state
            .messages
            .iter()
            .rfind(|row| {
                row.thread == message.thread
                    && !row.ignored
                    && row.reply.is_none()
                    && match self.mode {
                        Mode::Mail => row.in_context(self.context()),
                        Mode::Task => row.issue == message.issue,
                        Mode::Triage => row.needs_triage(self.context()),
                        Mode::Ledger => in_ledger(row),
                        Mode::Briefing | Mode::Calendar | Mode::Outbox => false,
                    }
            })
            .filter(|last| last.mail.id != message.mail.id)
    }

    pub(super) fn render(&self, frame: &mut Frame) {
        self.draw(frame);
        self.draw_spotlight(frame);
        if let Some(message) = &self.reconnect
            && self.input.is_none()
            && self.triage.dialog.is_none()
            && !self.outbox_busy()
            && self.reserve.is_none()
        {
            // Reserve the ordinary status row. Keep confirmation content and
            // key bindings in place while the transport waits for a new login.
            let area = frame.area();
            let from_bottom = if self.workspace { 2 } else { 3 };
            if area.height >= from_bottom {
                let row = Rect::new(area.x, area.bottom() - from_bottom, area.width, 1);
                frame.render_widget(ratatui::widgets::Clear, row);
                frame.render_widget(
                    Paragraph::new(message.as_str()).fg(theme::ERROR),
                    inset(row),
                );
            }
        }
        theme::finish(frame, self.monochrome);
    }

    fn draw(&self, frame: &mut Frame) {
        // Long addresses and the scope of consent must survive narrow splits.
        let info_rows = self.input.as_ref().map_or(1, |input| {
            input.confirmation_rows(inset(frame.area()).width)
        });
        let [header, main, info, footer, modes] = Layout::vertical([
            Constraint::Length(u16::from(!self.workspace)),
            Constraint::Min(0),
            Constraint::Length(info_rows),
            Constraint::Length(1),
            Constraint::Length(u16::from(!self.workspace)),
        ])
        .areas(frame.area());
        if !self.workspace {
            self.bars(frame, header, modes);
        }
        frame.buffer_mut().set_style(footer, theme::strip());
        let footer = inset(footer);
        let info = inset(info);
        if self.triage_overlay(frame, main, info, footer) {
            return;
        }
        if self.mode == Mode::Outbox && self.outbox_busy() {
            self.outbox_overlay(frame, main.union(footer));
            return;
        }
        if let Some(edit) = self.pending_draft() {
            self.review_draft(frame, main, info, footer, edit);
            return;
        }
        if self.reserve.is_some() {
            self.render_reserve(frame, main.union(footer));
            return;
        }
        if let Some(preview) = &self.preview {
            let hints = match preview {
                Preview::Exports(panel) => panel.hints(),
                Preview::Tasks(panel) => panel.hints(),
                Preview::Help { .. } if footer.width >= 58 => {
                    "j/k scroll   PgUp/Dn page   / find   n/N match   Esc back"
                }
                Preview::Help { .. } if footer.width >= 31 => "j/k scroll   / find   Esc back",
                Preview::Help { .. } | Preview::Text(_) => "j/k scroll   Esc back",
                Preview::Sync { .. } => "j/k scroll   r refresh   Esc back",
            };
            let area = if matches!(preview, Preview::Help { .. }) {
                inset(main)
            } else {
                main
            };
            if let Preview::Exports(panel) = preview {
                panel.draw(frame, area);
            } else {
                self.focused_text(frame, area, preview.lines(self, area.width));
            }
            if self.input.is_some() {
                self.footer(frame, info, footer);
            } else {
                if !self.notice.is_empty() {
                    let color = if self.notice_error {
                        theme::ERROR
                    } else {
                        theme::QUIET
                    };
                    frame.render_widget(Paragraph::new(clean(&self.notice)).fg(color), info);
                }
                frame.render_widget(Paragraph::new(theme::hints(hints)), footer);
            }
            return;
        }
        let outbox_hints = self.mode == Mode::Outbox
            && self.input.is_none()
            && self.bar_cursor.is_none()
            && self.vim_prefix.is_none();
        if let Some(cursor) = &self.bar_cursor {
            frame.render_widget(Paragraph::new(cursor.hint(footer.width)), footer);
        } else if !outbox_hints {
            self.footer(frame, info, footer);
        }
        if self
            .input
            .as_ref()
            .is_some_and(|input| input.choices(frame, main, self.selection()))
        {
            return;
        }
        // Separate the first result from the context bar, but keep the
        // preview usable on short screens and when the reader is expanded.
        let main = if !self.workspace && main.height >= 26 {
            skip_top(main)
        } else {
            main
        };
        if self.mode == Mode::Outbox {
            self.outbox_draw(frame, main);
            if outbox_hints {
                self.outbox_footer(frame, info, footer);
            }
        } else if self.mode.global() {
            self.overview_view(frame, main);
        } else if self.mode == Mode::Ledger {
            self.draw_ledger(frame, main);
        } else if self.mode == Mode::Task {
            self.draw_tasks(frame, main);
        } else if self.sidepane && !self.detail && main.width >= 96 {
            let [mail, _, tasks] = Layout::horizontal([
                Constraint::Fill(3),
                Constraint::Length(2),
                Constraint::Fill(2),
            ])
            .areas(main);
            self.draw_mail(frame, mail);
            self.sidebar(frame, tasks);
        } else {
            self.draw_mail(frame, main);
        }
    }

    fn text(&self, frame: &mut Frame, area: Rect, lines: Vec<Line<'static>>, scroll: u16) {
        let text = Paragraph::new(lines)
            .wrap(Wrap { trim: false })
            .scroll((scroll, 0));
        frame.render_widget(text, area);
    }

    fn draw_mail(&self, frame: &mut Frame, area: Rect) {
        let messages = self.messages();
        let compact = !self.detail && area.width < 78;
        let (list, status, mut reader) = mail_panes(area, messages.len(), self.detail);
        let position = messages.iter().position(|m| m.mail.id == self.selected);
        let archive = self.mode == Mode::Mail;
        let label = if self.detail {
            "Message"
        } else if archive {
            &format!("Mail · {}", self.context())
        } else {
            "Triage"
        };
        self.status(frame, status, label, position, messages.len());
        if !list.is_empty() {
            let items = index::mail(self, &messages, inset(list).width.into());
            self.draw_index(frame, list, List::new(items), position, true);
        }
        if self.mode == Mode::Triage
            && let Some(message) = self.message()
        {
            reader = self.triage_status(frame, reader, message);
        }
        if let Some(t) = self.linked_task()
            && reader.height >= 8
            && (!self.sidepane || self.detail || frame.area().width < 96)
        {
            // Leave a blank line even when a notice or prompt fills the footer.
            reader.height -= 1;
            let mut label = Line::from("Linked task  ".fg(theme::LABEL));
            label.spans.extend(todo_title(t).spans);
            let mut lines = vec![label, clip(&clean(&t.title), reader.width.into()).into()];
            if reader.height > 9 && (t.deadline.is_some() || t.scheduled.is_some()) {
                lines.push(clip(&dates(t), reader.width.into()).into());
            }
            let [content, link] =
                Layout::vertical([Constraint::Min(0), Constraint::Length(lines.len() as u16)])
                    .areas(reader);
            reader = content;
            frame.render_widget(Paragraph::new(lines), inset(link));
        }
        let reader = reading_column(if compact || self.message().is_none() {
            inset(reader)
        } else {
            reader
        });
        self.focused_text(
            frame,
            reader,
            self.message_lines(compact, reader.width.into()),
        );
    }

    // Keep the action outside the scrolling message, including in detail view.
    // On a narrow terminal use a short strip above the message instead.
    fn triage_status(&self, frame: &mut Frame, area: Rect, message: &Message) -> Rect {
        let wide = has_status_pane(area);
        let choice = self.triage_choice(message);
        if !wide && (choice.is_none() || area.height < 6) {
            return area;
        }
        let (line, default) = choice.unwrap_or_default();
        let (action, argument) = line
            .split_once(char::is_whitespace)
            .map_or((line, ""), |(verb, arg)| (verb, arg.trim()));
        let sender = || {
            message
                .email_sender()
                .unwrap_or_else(|| clean(&message.mail.from))
        };
        let (name, label, value) = match action {
            "acknowledge" if default => (
                "Acknowledge · default",
                "Reason",
                "You chose this example. Apply keeps the rule.".into(),
            ),
            "ignore" if default => {
                let threshold = self
                    .state
                    .status
                    .live
                    .as_ref()
                    .and_then(|s| s["similarity"]["threshold"].as_f64())
                    .unwrap_or(0.90);
                (
                    "Ignore · default",
                    "Reason",
                    format!(
                        "Matches a trial example from {} (cosine ≥ {threshold:.2})",
                        sender()
                    ),
                )
            }
            "ignore" if message.slack.is_some() => (
                "Ignore",
                "Scope",
                "This conversation in every context".into(),
            ),
            "ignore" => ("Ignore", "Scope", "This message in every context".into()),
            "ignore-sender" => ("Ignore sender", "Past and future mail from", sender()),
            "acknowledge" => ("Acknowledge", "", String::new()),
            "needs-reply" if message.slack.is_some() => {
                ("Reply in Slack", "Task note", clean(argument))
            }
            "needs-reply" if message.mail.id.starts_with("imap:") => {
                ("Needs reply · task only", "Task note", clean(argument))
            }
            "needs-reply" => ("Needs reply", "Reply instructions", clean(argument)),
            "needs-action" => ("Needs action", "Action notes", clean(argument)),
            "wrong-context" => ("Move", "Destination", clean(argument)),
            "add-context" => ("Add context", "Additional context", clean(argument)),
            "assign-task" | "assign-issue" => {
                let mut task = clean(argument);
                if let Some(t) = self
                    .state
                    .todos
                    .iter()
                    .find(|t| t.key.eq_ignore_ascii_case(argument))
                {
                    task.push_str(" · ");
                    task.push_str(&clean(&t.title));
                }
                ("Link task", "Task", task)
            }
            _ => ("Undecided", "", String::new()),
        };
        let color = if default {
            theme::WHEN
        } else if choice.is_some() {
            theme::REQUEST
        } else {
            theme::QUIET
        };
        let mut title = Line::from(vec!["Action   ".fg(theme::LABEL), name.fg(color).bold()]);
        let controls = match action {
            "" => ": Choose an action",
            "acknowledge" => "A Clear   : Replace",
            "ignore-sender" => "X Clear   : Replace",
            "needs-reply" if self.vim => "R Clear   : Replace",
            "ignore" => "x Clear   : Replace",
            _ => ":clear Clear   : Replace",
        };
        if !wide {
            let rows = if !value.is_empty() && area.height >= 8 {
                2
            } else {
                1
            };
            let [strip, reader] =
                Layout::vertical([Constraint::Length(rows), Constraint::Min(0)]).areas(area);
            let strip = inset(strip);
            let width = usize::from(strip.width);
            if title.width() + controls.width() + 3 <= width {
                title.push_span("   ");
                title.spans.extend(theme::hints(controls).spans);
            }
            frame.render_widget(
                Paragraph::new(vec![title, clip(&value, width).into()]),
                strip,
            );
            return reader;
        }
        let (reader, pane) = status_pane(frame, area);
        let mut lines = vec![title];
        if !value.is_empty() {
            lines.push(Line::default());
            lines.push(label.fg(theme::LABEL).into());
            lines.push(Line::from(body::highlight(&value)));
        }
        if let Some(note) = &message.note {
            lines.push(Line::default());
            let label = if message.slack.is_some() {
                "Your note"
            } else {
                "Mail note"
            };
            lines.push(label.fg(theme::LABEL).into());
            lines.push(Line::from(body::highlight(note)));
        }
        let body = Paragraph::new(lines).wrap(Wrap { trim: true });
        let height = body.line_count(pane.width);
        let rows = height.min(usize::from(pane.height - 2)) as u16;
        let [text, hint, keys] = Layout::vertical([
            Constraint::Length(rows),
            Constraint::Length(1),
            Constraint::Min(0),
        ])
        .areas(pane);
        frame.render_widget(body, text);
        if height > usize::from(rows) {
            frame.render_widget(Paragraph::new("…").fg(theme::QUIET), hint);
        }
        frame.render_widget(Paragraph::new(theme::hints(controls)), keys);
        reader
    }

    fn sidebar(&self, frame: &mut Frame, area: Rect) {
        let [title, body] =
            Layout::vertical([Constraint::Length(1), Constraint::Min(0)]).areas(area);
        if let Some(t) = self.linked_task() {
            frame.render_widget(
                Paragraph::new(" Linked task   ·   t open").style(self.bar()),
                title,
            );
            self.text(frame, body, self.task_detail(t, body), 0);
        } else {
            let tasks: Vec<_> = self.tasks().into_iter().filter(|t| !t.completed).collect();
            frame.render_widget(
                Paragraph::new(format!(
                    " {}   ·   {} open tasks",
                    self.context(),
                    tasks.len()
                ))
                .style(self.bar()),
                title,
            );
            let index = index::todos(&tasks, &self.state.messages, body.width.into(), None);
            frame.render_widget(List::new(index.window(body.height).0), body);
        }
    }

    fn draw_tasks(&self, frame: &mut Frame, area: Rect) {
        let (index, pos, count) = self.task_index(inset(area).width.into());
        let wide = area.width >= 106 && !self.detail;
        let rows = if self.detail || !wide && self.focus_mail {
            0
        } else {
            index_rows(index.len(), area.height, area.height / 4, MIN_TASK_ROWS)
        };
        // Short lists already have padding. Keep a full page of tasks visible
        // and put the gap outside the scrolling project tree when it fills up.
        let gap = u16::from(rows > 0 && index.len() >= usize::from(rows));
        let [list, _, status, body] = Layout::vertical([
            Constraint::Length(rows),
            Constraint::Length(gap),
            Constraint::Length(1),
            Constraint::Min(0),
        ])
        .areas(area);
        self.status(frame, status, "Tasks", pos, count);
        if rows > 0 {
            let (items, selected) = index.window(list.height);
            self.draw_index(frame, list, List::new(items), selected, !self.focus_mail);
        }
        if let Some(label) = self.folded_project() {
            frame.render_widget(Paragraph::new(label), inset(below_bar(body)));
            return;
        }
        let Some(todo) = self.todo() else {
            frame.render_widget(
                Paragraph::new("No tasks here. Use :new-task Title or request work in triage."),
                inset(below_bar(body)),
            );
            return;
        };
        self.correspondence(frame, body, wide, &todo.key, |details| {
            self.task_detail(todo, details)
        });
    }

    pub(super) fn correspondence(
        &self,
        frame: &mut Frame,
        body: Rect,
        wide: bool,
        key: &str,
        detail: impl FnOnce(Rect) -> Vec<Line<'static>>,
    ) {
        let messages = self.messages();
        let mut left = body;
        let mut reader = None;
        if wide && !messages.is_empty() {
            let [details, gutter, content] = Layout::horizontal([
                Constraint::Percentage(45),
                Constraint::Length(3),
                Constraint::Min(0),
            ])
            .areas(body);
            let divider = Rect::new(
                gutter.x + 1,
                gutter.y + 1,
                1,
                gutter.height.saturating_sub(2),
            );
            frame.render_widget(
                Block::default()
                    .borders(Borders::LEFT)
                    .border_style(Style::new().fg(theme::RULE)),
                divider,
            );
            left = details;
            reader = Some(content);
        }
        let only_mail = !wide && self.focus_mail;
        // The viewport depends on the total, never the selected row. Leave
        // space for the task (or narrow reader), label and both blank lines.
        let bar = u16::from(!(only_mail && self.detail));
        let gap = u16::from(bar > 0 && body.height >= 9);
        let available = body.height.saturating_sub(bar + 2 * gap);
        // Keep six lines for details when possible. On very short screens
        // keep at least the task title or the start of the message visible.
        let capacity = available
            .saturating_sub(6)
            .max(4)
            .min(available.saturating_sub(1));
        let link_rows = if bar > 0 {
            (messages.len().clamp(4, 8) as u16).min(capacity)
        } else {
            0
        };
        let [details, link_bar, _, links, _, mail] = Layout::vertical([
            if only_mail {
                Constraint::Length(0)
            } else {
                Constraint::Min(0)
            },
            Constraint::Length(bar),
            Constraint::Length(gap),
            Constraint::Length(link_rows),
            Constraint::Length(gap),
            if only_mail {
                Constraint::Min(0)
            } else {
                Constraint::Length(0)
            },
        ])
        .areas(left);
        if !only_mail {
            let details = inset(if body.height >= 20 {
                skip_top(details)
            } else {
                details
            });
            let lines = detail(details);
            if self.focus_mail {
                self.text(frame, details, lines, 0);
            } else {
                self.focused_text(frame, details, lines);
            }
        } else {
            reader = Some(mail);
        }
        let pos = messages.iter().position(|m| m.mail.id == self.linked());
        if bar > 0 {
            let caption = if self.focus_mail {
                let parent = if self.mode == Mode::Ledger && self.finance_context() {
                    "documents"
                } else if self.mode == Mode::Ledger {
                    "orders"
                } else {
                    "tasks"
                };
                format!(" {}   ·   Tab {parent}", clean(key))
            } else if messages.is_empty() && self.mode == Mode::Ledger {
                String::new()
            } else if messages.is_empty() {
                " :attach".into()
            } else {
                " Tab messages".into()
            };
            let label = format!(
                "  Correspondence  {}/{}   {caption}",
                pos.map(|n| n + 1).unwrap_or(0),
                messages.len()
            );
            frame.render_widget(Paragraph::new(label).style(self.bar()), link_bar);
            let items = index::mail(self, &messages, inset(links).width.into());
            self.draw_index(frame, links, List::new(items), pos, self.focus_mail);
        }
        if let Some(pane) = reader {
            let pane = inset(if wide && body.height >= 20 {
                skip_top(pane)
            } else {
                pane
            });
            let pane = reading_column(pane);
            let lines = self.message_lines(false, pane.width.into());
            if self.focus_mail {
                self.focused_text(frame, pane, lines);
            } else {
                self.text(frame, pane, lines, 0);
            }
        }
    }

    fn footer(&self, frame: &mut Frame, info: Rect, footer: Rect) {
        if self.input.as_ref().is_some_and(|i| i.spotlight.is_some()) {
            frame.render_widget(
                Paragraph::new(theme::hints("↑/↓ Select   Enter Open   Esc Cancel")),
                footer,
            );
            return;
        }
        let status = &self.state.status;
        let hint = if !self.notice.is_empty() {
            if self.notice_error {
                clean(&self.notice).fg(theme::ERROR)
            } else {
                Span::raw(clean(&self.notice))
            }
        } else if self.disconnected {
            "State unavailable · last known view".fg(theme::ERROR)
        } else if let Some(input) = &self.input {
            Span::raw(clean(&input.hint(self)))
        } else if status.configured
            && let Some(until) = &status.retry_after
        {
            format!("Sync paused until {}", clean(until)).fg(theme::ERROR)
        } else if (status.configured || status.live.is_some())
            && let Some(problem) = status.reader_problem()
        {
            clean(problem).fg(theme::ERROR)
        } else if self.sidepane
            && matches!(self.mode, Mode::Mail | Mode::Triage)
            && footer.width < 96
        {
            "Task pane needs 96 columns · t to open Task".into()
        } else if let Some((view, _, _)) = self.origins.last()
            && self.can_return()
        {
            format!("Esc returns to {}", view.label()).into()
        } else if let Some(oldest) = &status.oldest_pending {
            format!("Oldest queued since {}", clean(oldest)).into()
        } else if status.live.is_some() {
            self.live_notice().into()
        } else if status.configured {
            format!(
                "Last sync · {}",
                clean(status.last_sync.as_deref().unwrap_or("never"))
            )
            .into()
        } else {
            Span::default()
        };
        // Keep mail sync separate from the current row and never truncate
        // another notice or a confirmation to make room for the indicator.
        if self.input.is_none() && !self.disconnected && !self.notice_error {
            let available = usize::from(info.width).saturating_sub(hint.width() + 2);
            if let Some(label) = self.sync_indicator(available) {
                frame.render_widget(Paragraph::new(label).right_aligned().fg(theme::QUIET), info);
            }
        }
        let mut hint = Paragraph::new(hint).fg(theme::QUIET);
        if info.height > 1 {
            hint = hint.wrap(Wrap { trim: true });
        }
        frame.render_widget(hint, info);
        if let Some(input) = &self.input {
            input.render(frame, footer);
            return;
        }
        let width = usize::from(footer.width);
        if let Some(prompt) = self.vim_prompt(width) {
            frame.render_widget(Paragraph::new(theme::hints(&prompt)), footer);
            return;
        }
        let draft_keys;
        let keys: &[&str] = if self.focused_reply().is_some() {
            draft_keys = self.draft_shortcuts();
            &draft_keys
        } else if self.vim {
            self.vim_shortcuts()
        } else if self.detail {
            &["Esc back", "PgUp/Dn scroll", "j/k move", ": action"]
        } else if self.mode.global() {
            self.overview_hints()
        } else if self.focus_mail {
            if self.mode == Mode::Ledger && self.finance_context() {
                &["Tab documents", "e mail note", ": action", "Enter view"]
            } else if self.mode == Mode::Ledger {
                &["Tab orders", ": links", "Enter view", "e mail note"]
            } else {
                &["Tab tasks", "e mail note", ": links", "Enter view"]
            }
        } else if self.mode == Mode::Ledger && self.finance_context() {
            &["Tab mail", ":filter", "/ find", "Enter view"]
        } else if self.mode == Mode::Ledger {
            &["Tab mail", ":filter", "Enter view", "z fold"]
        } else if self.mode == Mode::Task && self.state.page.is_some() {
            &[
                "Tab mail",
                "x status",
                "e note",
                ": edit",
                ":deadline",
                ":schedule",
            ]
        } else if self.mode == Mode::Task {
            &[
                "Tab mail", "x status", "e note", ": edit", ":window", ":block",
            ]
        } else if self.mode == Mode::Mail {
            &["/ search", ": edit", "p task pane"]
        } else {
            &[": action", "p task pane"]
        };
        let help = if self.vim && self.workspace {
            "   ? More"
        } else if self.vim {
            "   ? help   :q quit"
        } else {
            "   ? help   q quit"
        };
        let tail = [help, "   ? help", ""]
            .into_iter()
            .find(|hint| keys[0].width() + hint.width() <= width)
            .unwrap_or_default();
        let update = if self.state.page.is_some() {
            "Space u update"
        } else {
            "Space u preview"
        };
        let extras = ["j/k move", "Enter view", update]
            .into_iter()
            .filter(|s| !self.vim && !keys.contains(s) && (!self.detail || *s != "Enter view"));
        let links = (self.state.page.is_some()
            && !self.state.slack_preview
            && !self.disconnected
            && !self.mode.global()
            && !self.task_focus()
            && !self.ledger_focus()
            && self
                .message()
                .is_some_and(|m| !m.ignored && m.reply.is_none() && m.slack.is_none()))
        .then_some("U Links");
        // Keep Apply visible in both keymaps, including a narrow split.
        let apply = self.has_triage_choices().then_some("W Apply all");
        let rest = apply
            .into_iter()
            .chain(keys[1..].iter().copied())
            .chain(links)
            .chain(extras);
        frame.render_widget(
            Paragraph::new(shortcuts(width, keys[0], rest, tail)),
            footer,
        );
    }
}
