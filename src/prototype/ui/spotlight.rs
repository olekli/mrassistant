//! Global navigation is a reader operation. The underlying view and its
//! selections stay pinned until Enter, including while archive results arrive.
use super::*;
use anyhow::Context;
use ratatui::widgets::{Block, Borders, Clear};

mod archive;

#[derive(Default)]
pub(super) struct Palette {
    index: usize,
    archive: archive::Archive,
}

enum Destination {
    Context(usize),
    Task(usize, String),
    Calendar(String),
    Ledger(usize, String, Option<usize>),
    Message(String),
    Archive,
}

struct Hit {
    destination: Destination,
    kind: &'static str,
    title: String,
    detail: String,
    rank: u8,
}

impl Hit {
    fn line(&self, width: usize) -> Line<'static> {
        let kind = if width >= 46 {
            format!("{:<10}", self.kind)
        } else {
            format!("{} ", self.kind)
        };
        let available = width.saturating_sub(kind.width());
        let detail = clip(&clean(&self.detail), available / 2);
        let title = clip(
            &clean(&self.title),
            available.saturating_sub(detail.width() + 1),
        );
        let gap = available.saturating_sub(title.width() + detail.width());
        Line::from(vec![
            kind.fg(theme::KEY),
            title.into(),
            " ".repeat(gap).into(),
            detail.fg(theme::QUIET),
        ])
    }
}

fn rank(query: &str, value: &str) -> Option<u8> {
    let value = value.to_lowercase();
    value.find(query).map(|pos| match pos {
        0 if value == query => 0,
        0 => 1,
        _ => 2,
    })
}

impl Todo {
    pub(super) fn matches_text(&self, query: &str) -> bool {
        [&self.key, &self.title, &self.summary]
            .into_iter()
            .chain(&self.project)
            .chain(&self.note)
            .chain(&self.notes)
            .chain(&self.deadline)
            .chain(&self.scheduled)
            .chain(self.checklist.iter().map(|item| &item.text))
            .any(|value| value.to_lowercase().contains(query))
            || self.clarification_matches(query)
    }
}

impl Palette {
    pub(super) fn reset(&mut self) {
        self.index = 0;
        self.archive.open = false;
    }

    fn hits(&self, app: &App, text: &str) -> Vec<Hit> {
        let text = text.trim();
        let query = text.to_lowercase();
        let mut hits = Vec::new();
        for (i, policy) in app.state.policies.iter().enumerate() {
            if let Some(rank) = rank(&query, &policy.name) {
                hits.push(Hit {
                    destination: Destination::Context(i),
                    kind: "Context",
                    title: policy.name.clone(),
                    detail: if app.has_triage(i) {
                        "Triage".into()
                    } else if let Some(view) = app.last_views.get(&policy.name) {
                        if view.session {
                            "Session"
                        } else {
                            view.reader.label()
                        }
                        .into()
                    } else {
                        "Open context".into()
                    },
                    rank,
                });
            }
        }
        if query.is_empty() {
            return hits;
        }
        for task in &app.state.todos {
            let Some(context) = app
                .state
                .policies
                .iter()
                .position(|p| p.name == task.context && p.has("Task"))
            else {
                continue;
            };
            let priority = rank(&query, &task.key)
                .into_iter()
                .chain(rank(&query, &task.title))
                .min()
                .or_else(|| {
                    (task.matches_text(&query) || task.context.to_lowercase().contains(&query))
                        .then_some(3)
                });
            if let Some(rank) = priority {
                hits.push(Hit {
                    destination: Destination::Task(context, task.key.clone()),
                    kind: "Task",
                    title: format!("{} {}", if task.completed { "✓" } else { "○" }, task.title),
                    detail: format!("{}  {}", task.context, task.key),
                    rank,
                });
            }
        }
        if app.policy().has("Calendar") {
            for event in app.searchable_events() {
                let Some(rank) = rank(&query, &event.title).or_else(|| {
                    [&event.location, &event.start, &event.calendar]
                        .iter()
                        .any(|s| s.to_lowercase().contains(&query))
                        .then_some(3)
                }) else {
                    continue;
                };
                hits.push(Hit {
                    destination: Destination::Calendar(event.id.clone()),
                    kind: "Event",
                    title: event.title.clone(),
                    detail: format!("{}  {}", event.start.replace('T', " "), event.calendar),
                    rank,
                });
            }
        }
        for (i, policy) in app
            .state
            .policies
            .iter()
            .enumerate()
            .filter(|(_, p)| p.has("Ledger"))
        {
            for (key, item, title, detail) in app.ledger_matches(policy.ledger.as_deref(), &query) {
                hits.push(Hit {
                    rank: rank(&query, &title)
                        .into_iter()
                        .chain(rank(&query, &detail))
                        .min()
                        .unwrap_or(3),
                    destination: Destination::Ledger(i, key, item),
                    kind: if policy.ledger.as_deref() == Some("invoices") {
                        "Document"
                    } else {
                        "Order"
                    },
                    title,
                    detail,
                });
            }
        }
        // Keep local rows in place when asynchronous mail results arrive.
        hits.sort_by_key(|h| h.rank);
        if app.policy().has("Mail") {
            self.add_mail(app, text, &mut hits);
        }
        hits
    }

    fn add_mail(&self, app: &App, text: &str, hits: &mut Vec<Hit>) {
        let add = |hits: &mut Vec<Hit>, m: &Message| {
            if m.reply.is_none() && app.mail_context(m).is_some() {
                hits.push(Hit {
                    destination: Destination::Message(m.mail.id.clone()),
                    kind: if m.slack.is_some() { "Slack" } else { "Mail" },
                    title: m.mail.subject.clone(),
                    detail: format!(
                        "{}  {}",
                        index::date(&m.mail.date, false),
                        index::sender(&m.mail.from)
                    ),
                    rank: 0,
                });
            }
        };
        let label = if app.state.page.is_none() {
            // The offline demo holds all headers in memory. The notmuch
            // phrase search is available on Enter, including body-only hits.
            let search = Search {
                text: text.to_owned(),
                ..Default::default()
            };
            for m in app.state.messages.iter().filter(|m| search.matches(m)) {
                add(hits, m);
            }
            "Search full mail text"
        } else {
            match self.archive.result(text) {
                Some(Ok(state)) => {
                    let page = state.page.as_ref().unwrap();
                    let messages: HashMap<_, _> =
                        state.messages.iter().map(|m| (&m.mail.id, m)).collect();
                    // A snapshot also contains unfiltered correspondence and
                    // triage rows. Only the page IDs are archive hits.
                    for id in &page.ids {
                        if let Some(m) = messages.get(id) {
                            add(hits, m);
                        }
                    }
                    return;
                }
                Some(Err(())) => "Archive unavailable · retry",
                None if !self.archive.open && text.chars().nth(1).is_none() => "Search Mail",
                None => "Searching Mail…",
            }
        };
        hits.push(Hit {
            destination: Destination::Archive,
            kind: "Archive",
            title: label.into(),
            detail: String::new(),
            rank: 0,
        });
    }
}

impl App {
    pub(super) fn start_search(&mut self, global: bool) {
        self.vim_prefix = None;
        self.motion.count = 0;
        let mut input = if self.mode == Mode::Mail && !self.detail && self.preview.is_none() {
            Input::new(Target::Search, String::new())
        } else {
            Input::search_line()
        };
        if global {
            input.spotlight = Some(Box::default());
        }
        self.input = Some(input);
    }

    pub(super) fn poll_spotlight(&mut self, dir: &Path) -> Option<Duration> {
        if !self.policy().has("Mail") {
            return None;
        }
        let input = self.input.as_mut()?;
        input.spotlight.as_ref()?;
        let text = input.text().to_owned();
        let palette = input.spotlight.as_mut()?;
        let delay = palette.archive.poll(dir, &self.state, &text);
        if delay.is_none()
            && std::mem::take(&mut palette.archive.open)
            && let Some(Ok(result)) = palette.archive.result(&text)
            && let Some(first) = result.page.as_ref().and_then(|p| p.ids.first()).cloned()
            && let Some(state) = palette.archive.take(&text)
        {
            self.preview = None;
            if let Err(e) = self.open_global_message(dir, state, first) {
                self.notice = e.to_string();
                self.notice_error = true;
            }
        }
        delay
    }

    pub(super) fn spotlight_key(&mut self, dir: &Path, key: KeyEvent) -> Result<()> {
        let mut input = self.input.take().unwrap();
        let mut palette = input.spotlight.take().unwrap();
        let text = input.text().trim();
        palette.archive.open = false;
        match key.code {
            Key::Esc => return Ok(()),
            Key::Backspace if input.text().is_empty() => {
                self.input = Some(input);
                return Ok(());
            }
            Key::Enter => {
                let hits = palette.hits(self, text);
                // A selected pending archive row may disappear with no
                // matches. Never silently redirect Enter to a different hit.
                if let Some(hit) = hits.into_iter().nth(palette.index) {
                    if matches!(hit.destination, Destination::Archive) && self.state.page.is_some()
                    {
                        palette.archive.open = true;
                        input.spotlight = Some(palette);
                        self.input = Some(input);
                        return Ok(());
                    }
                    let result = self.open_hit(dir, hit.destination, text, &mut palette);
                    if let Err(e) = result {
                        input.spotlight = Some(palette);
                        self.input = Some(input);
                        return Err(e);
                    }
                    self.preview = None;
                    self.scroll = 0;
                    return Ok(());
                }
            }
            Key::Down | Key::Tab | Key::PageDown => {
                let last = palette.hits(self, text).len().saturating_sub(1);
                palette.index =
                    last.min(palette.index + if key.code == Key::PageDown { 8 } else { 1 });
            }
            Key::Up | Key::BackTab | Key::PageUp => {
                palette.index =
                    palette
                        .index
                        .saturating_sub(if key.code == Key::PageUp { 8 } else { 1 });
            }
            _ => {
                let before = input.text().to_owned();
                input.edit_line(key);
                if input.text() != before {
                    palette.reset();
                }
            }
        }
        input.spotlight = Some(palette);
        self.input = Some(input);
        Ok(())
    }

    fn open_hit(
        &mut self,
        dir: &Path,
        target: Destination,
        text: &str,
        palette: &mut Palette,
    ) -> Result<()> {
        match target {
            Destination::Context(context) => return self.choose_context(dir, context),
            Destination::Task(context, key) => {
                let origin =
                    self.mode
                        .global()
                        .then_some((self.mode, self.context_index, self.detail));
                self.change_context(context)?;
                self.enter_view(Mode::Task);
                self.origins.extend(origin);
                self.task = key;
            }
            Destination::Calendar(id) => {
                self.mode(Mode::Calendar)?;
                self.overview_select_event(&id);
            }
            Destination::Ledger(context, key, item) => {
                self.change_context(context)?;
                self.enter_view(Mode::Ledger);
                self.reveal_ledger_row(key, item);
            }
            Destination::Message(id) => {
                if let Some(state) = palette.archive.take(text) {
                    return self.open_global_message(dir, state, id);
                }
                ensure!(self.state.page.is_none(), "Search results changed");
                let context = self
                    .state
                    .messages
                    .iter()
                    .find(|m| m.mail.id == id)
                    .and_then(|m| self.mail_context(m))
                    .context("Message has no active context")?;
                self.change_context(context)?;
                self.mode(Mode::Mail)?;
                self.selected = id;
            }
            Destination::Archive => return self.search_offline(dir, text.to_owned(), true),
        }
        self.select(dir, 0);
        Ok(())
    }

    // Keep shared mail in the current context. Otherwise prefer the first
    // eligible membership in the user's header order.
    fn mail_context(&self, message: &Message) -> Option<usize> {
        let available =
            |p: &crate::prototype::policy::Policy| p.has("Mail") && message.in_context(&p.name);
        if available(self.policy()) {
            Some(self.context_index)
        } else {
            self.state.policies.iter().position(available)
        }
    }

    fn open_global_message(&mut self, dir: &Path, mut state: Snapshot, id: String) -> Result<()> {
        let index = state
            .messages
            .iter()
            .find(|m| m.mail.id == id)
            .and_then(|m| self.mail_context(m))
            .context("Message has no active context")?;
        let name = &self.state.policies[index].name;
        let page = state.page.as_mut().context("Missing archive page")?;
        if page.total == page.ids.len() {
            // A complete set can be narrowed without another trip over SSH.
            page.ids.retain(|id| {
                state
                    .messages
                    .iter()
                    .any(|m| &m.mail.id == id && m.in_context(name))
            });
            page.total = page.ids.len();
            page.context = Some(name.clone());
        } else if page.context_filter {
            state = crate::prototype::refresh::page(
                dir,
                &self.state,
                0,
                page.query.clone(),
                Some(name),
            )?;
            ensure!(
                state.page.as_ref().is_some_and(|p| p.ids.contains(&id)),
                "Search results changed"
            );
        }
        self.change_context(index)?;
        self.show_page(dir, state, Some(id))
    }

    pub(super) fn draw_spotlight(&self, frame: &mut Frame) {
        let Some(input) = &self.input else { return };
        let Some(palette) = &input.spotlight else {
            return;
        };
        let hits = palette.hits(self, input.text());
        let area = frame.area();
        let width = area
            .width
            .saturating_sub(if area.width >= 60 { 8 } else { 0 })
            .min(96);
        let height = area
            .height
            .saturating_sub(if area.height >= 10 { 4 } else { 0 })
            .min(15);
        let panel = Rect::new(
            area.x + (area.width - width) / 2,
            area.y + (area.height - height) / 3,
            width,
            height,
        );
        let border = Block::default()
            .borders(if height >= 6 {
                Borders::ALL
            } else {
                Borders::NONE
            })
            .border_style(theme::RULE)
            .style(Style::new().bg(theme::PAPER));
        let inner = border.inner(panel);
        frame.render_widget(Clear, panel);
        frame.render_widget(border, panel);
        let [title, prompt, list, status] = Layout::vertical([
            Constraint::Length(u16::from(inner.height >= 3)),
            Constraint::Length(1),
            Constraint::Min(0),
            Constraint::Length(u16::from(inner.height >= 4)),
        ])
        .areas(inner);
        let selected = palette.index;
        let count = if selected >= hits.len() {
            String::new()
        } else {
            format!("   {}/{}", selected + 1, hits.len())
        };
        frame.render_widget(
            Paragraph::new(format!("  Global search{count}")).style(self.bar()),
            title,
        );
        frame
            .buffer_mut()
            .set_style(prompt, Style::new().bg(theme::SOFT).fg(theme::MARK));
        input.render(frame, render::inset(prompt));
        if hits.is_empty() {
            frame.render_widget(
                Paragraph::new("No matches").fg(theme::QUIET),
                render::inset(list),
            );
        } else {
            let width = render::inset(list).width.into();
            let start = (selected + 1)
                .min(hits.len())
                .saturating_sub(usize::from(list.height));
            let rows = hits
                .iter()
                .skip(start)
                .take(list.height.into())
                .map(|h| h.line(width));
            self.draw_index(
                frame,
                list,
                List::new(rows),
                (selected < hits.len()).then_some(selected.saturating_sub(start)),
                true,
            );
        }
        let status_line = if self.notice_error {
            clean(&self.notice).fg(theme::ERROR)
        } else {
            let hint = match hits.get(selected).map(|h| &h.destination) {
                _ if input.text().is_empty() => {
                    "Type a context, task, message, order, document or event"
                }
                Some(Destination::Task(..)) => "Open task in its context",
                Some(Destination::Context(_)) => "Switch context",
                Some(Destination::Calendar(_)) => "Show in Calendar",
                Some(Destination::Ledger(..)) => "Show in Ledger",
                Some(Destination::Message(_)) => "Open in Mail",
                Some(Destination::Archive) => "Search the full archive",
                None => "Edit your search or press Esc",
            };
            let status = match palette.archive.result(input.text()) {
                Some(Ok(s)) => format!("{} in Mail   ·   {hint}", s.page.as_ref().unwrap().total),
                Some(Err(())) => "Mail unavailable · select Archive to retry".to_owned(),
                _ => hint.to_owned(),
            };
            status.fg(theme::QUIET)
        };
        frame.render_widget(Paragraph::new(status_line), render::inset(status));
    }
}

#[cfg(test)]
mod tests;
