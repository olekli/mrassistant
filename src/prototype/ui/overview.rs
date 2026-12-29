//! Global views have independent cursors and filters. Neither browsing nor
//! changing the displayed scope changes the working context or the Task cursor.
use super::super::planning::{Calendar, Event, Planning};
use super::*;
use chrono::NaiveDate;

mod agenda;
mod briefing;
#[cfg(test)]
mod tests;

#[derive(Default)]
pub(super) struct State {
    briefs: Cursor,
    appointments: Cursor,
    attention_only: bool,
    briefing_context: Option<String>,
    calendar_context: Option<String>,
    calendar: Option<String>,
    windows: bool,
    start: Option<NaiveDate>,
    jump_from_selection: bool,
}

#[derive(Default)]
struct Cursor {
    keys: Vec<String>,
    position: usize,
    query: String,
}

impl Cursor {
    fn key(&self) -> Option<&str> {
        self.keys.get(self.position).map(String::as_str)
    }

    fn step(&mut self, keys: Vec<String>, initial: usize, delta: isize) {
        // Prefer the next surviving row in the previous order, even after
        // a simultaneous rerank, insertion or removal of several tasks.
        let pos = self.keys[self.position..]
            .iter()
            .chain(self.keys[..self.position].iter().rev())
            .find_map(|key| keys.iter().position(|k| k == key))
            .unwrap_or(initial);
        self.position = pos
            .saturating_add_signed(delta)
            .min(keys.len().saturating_sub(1));
        self.keys = keys;
    }

    fn reset(&mut self) {
        self.position = 0;
        self.keys.clear();
    }
}

impl App {
    pub(super) fn open_global_briefing(&mut self) -> Result<()> {
        self.mode(Mode::Briefing)?;
        self.overview.briefs.reset();
        self.overview_filter("all")
    }

    pub(super) fn overview_task(&self) -> Option<&Todo> {
        let key = match self.mode {
            Mode::Calendar => self.overview_event()?.task.as_deref()?,
            Mode::Briefing => self.overview.briefs.key()?,
            _ => return None,
        };
        self.task_for_key(key)
    }

    fn task_for_key(&self, key: &str) -> Option<&Todo> {
        self.state.todos.iter().find(|t| t.key == key)
    }

    pub(super) fn overview_step(&mut self, delta: isize) {
        if self.mode == Mode::Calendar {
            self.step_calendar(delta);
        } else {
            let keys = self.briefs().iter().map(|b| b.task.key.clone()).collect();
            self.overview.briefs.step(keys, 0, delta);
        }
        let empty = if self.mode == Mode::Calendar {
            self.overview.appointments.key().is_none()
        } else {
            self.overview.briefs.key().is_none()
        };
        if empty {
            self.detail = false;
        }
        if empty || delta != 0 {
            self.scroll = 0;
        }
    }

    pub(super) fn overview_filter(&mut self, arg: &str) -> Result<()> {
        let arg = arg.trim();
        let (kind, arg) = match arg.split_once(':') {
            Some(("calendar", name)) => ("calendar", name.trim()),
            Some(("context", name)) => ("context", name.trim()),
            _ => ("", arg),
        };
        let is = |name: &str| name.eq_ignore_ascii_case(arg);
        let context = self
            .contexts()
            .find(|name| kind != "calendar" && is(name))
            .map(str::to_owned);
        let state = &mut self.overview;
        if self.mode == Mode::Briefing {
            if kind.is_empty() && (is("attention") || is("all")) {
                state.attention_only = is("attention");
                state.briefing_context = None;
            } else {
                ensure!(context.is_some(), "Choose attention, all or a context");
                state.briefing_context = context;
            }
        } else if self.state.page.is_none() && kind.is_empty() && is("windows") {
            state.windows = !state.windows;
        } else if (kind.is_empty() && is("all")) || context.is_some() {
            state.calendar_context = context;
            state.calendar = None;
        } else {
            let cal = self
                .state
                .planning
                .calendars
                .iter()
                .find(|cal| kind != "context" && is(&cal.name))
                .ok_or_else(|| anyhow::anyhow!("Choose all, a calendar or a context"))?;
            state.calendar = Some(cal.name.clone());
            state.calendar_context = None;
        }
        self.detail = false;
        self.scroll = 0;
        self.overview_step(0);
        Ok(())
    }

    pub(super) fn overview_find(&mut self, query: Option<&str>, backward: bool) -> Result<()> {
        self.overview_step(0);
        let calendar = self.mode == Mode::Calendar;
        let cursor = if calendar {
            &self.overview.appointments
        } else {
            &self.overview.briefs
        };
        let term = query.unwrap_or(&cursor.query).trim().to_lowercase();
        ensure!(!term.is_empty(), "Use / to start a search");
        let matches = |s: &str| s.to_lowercase().contains(&term);
        let hits: Vec<_> = if calendar {
            self.appointments()
                .iter()
                .enumerate()
                .filter_map(|(i, a)| matches(&a.event.title).then_some(i))
                .collect()
        } else {
            self.briefs()
                .iter()
                .enumerate()
                .filter_map(|(i, brief)| {
                    let t = brief.task;
                    let hit = [
                        Some(t.title.as_str()),
                        Some(&t.context),
                        Some(&t.key),
                        Some(brief.reason),
                        Some(brief.section.label()),
                        t.deadline.as_deref(),
                        t.project.as_deref(),
                        t.parent.as_deref(),
                    ]
                    .into_iter()
                    .flatten()
                    .any(|s| matches(s));
                    (hit || t.clarification_matches(&term)).then_some(i)
                })
                .collect()
        };
        let current = query.is_none().then_some(cursor.position);
        let found = vim::next_match(&hits, current, backward, 1)?;
        let cursor = if calendar {
            &mut self.overview.appointments
        } else {
            &mut self.overview.briefs
        };
        cursor.query = term;
        cursor.position = hits[found];
        if calendar {
            self.overview.jump_from_selection = true;
        }
        self.notice = format!("Match {} of {}", found + 1, hits.len());
        self.scroll = 0;
        Ok(())
    }

    pub(super) fn overview_lines(&self, area: Rect) -> Vec<Line<'static>> {
        if self.mode == Mode::Briefing {
            self.briefing_lines(usize::from(area.width))
        } else {
            self.appointment_lines()
        }
    }

    pub(super) fn overview_view(&self, frame: &mut Frame, area: Rect) {
        let width = usize::from(render::inset(area).width);
        let index = if self.mode == Mode::Briefing {
            self.briefing_index(width)
        } else {
            self.agenda_index(width)
        };
        let mut warnings = index.warnings;
        if self.disconnected {
            warnings.insert(0, "Offline · showing last known data".into());
        }
        let alert = (warnings.len() as u16).min(area.height.saturating_sub(3));
        let height = area.height.saturating_sub(alert);
        let rows = if self.detail {
            0
        } else {
            let mut preferred = height / 2;
            if self.mode == Mode::Briefing {
                // Allow all five headings and one task even on short screens.
                let minimum = index.rows.groups.len() as u16 + 1;
                preferred = preferred.max(minimum.min(height.saturating_sub(3)));
            }
            render::index_rows(index.rows.len(), height, preferred, 5)
        };
        let [alert, title, list, _, status, detail] = Layout::vertical([
            Constraint::Length(alert),
            Constraint::Length(u16::from(rows > 0 && height >= 10)),
            Constraint::Length(rows),
            Constraint::Length(u16::from(rows > 0 && height >= 7)),
            Constraint::Length(1),
            Constraint::Min(0),
        ])
        .areas(area);
        for (i, message) in warnings.iter().take(usize::from(alert.height)).enumerate() {
            let row = Rect::new(alert.x, alert.y + i as u16, alert.width, 1);
            frame.render_widget(
                Line::from(format!("! {}", clean(message))).fg(theme::ERROR),
                render::inset(row),
            );
        }
        frame.render_widget(
            Paragraph::new(clip(&index.status, status.width.into())).style(self.bar()),
            status,
        );
        if rows > 0 {
            frame.render_widget(index.title.fg(theme::LABEL).bold(), render::inset(title));
            let (items, position) = index.rows.window(list.height);
            self.draw_index(frame, list, List::new(items), position, true);
        }
        let detail = render::inset(render::below_bar(detail));
        self.focused_text(frame, detail, self.overview_lines(detail));
    }
}

// A line occupies exactly the requested number of terminal cells. External
// titles and names must be safe even in the middle of a styled table.
fn field(text: &str, width: usize) -> String {
    let mut value = clip(&clean(text), width.saturating_sub(1));
    value.push_str(&" ".repeat(width - value.width()));
    value
}

#[derive(Default)]
struct Index {
    title: Line<'static>,
    rows: Rows,
    warnings: Vec<String>,
    status: String,
}

#[derive(Default)]
struct Rows {
    lines: Vec<Line<'static>>,
    groups: Vec<usize>,
    selected: Option<usize>,
}

impl Rows {
    fn len(&self) -> usize {
        self.lines.len()
    }

    fn group(&mut self, heading: Line<'static>) {
        self.groups.push(self.len());
        self.lines.push(heading);
    }

    fn push(&mut self, line: Line<'static>, selected: bool) {
        if selected {
            self.selected = Some(self.len());
        }
        self.lines.push(line);
    }

    fn window(mut self, height: u16) -> (Vec<Line<'static>>, Option<usize>) {
        let height = usize::from(height);
        if height == 0 {
            return (Vec::new(), None);
        }
        let pos = self.selected.unwrap_or_default();
        let mut start = (pos + 1).saturating_sub(height);
        // Empty sections have no selectable rows. Reveal any trailing ones
        // at the last entry, keeping space for that entry and its heading.
        if height >= 2 && (pos + 1..self.len()).all(|i| self.groups.contains(&i)) {
            start = self.len().saturating_sub(height).min(pos.saturating_sub(1));
        }
        // Keep the first visible entry's day or group when paging through
        // a long agenda. Never overwrite the cursor on a tiny terminal.
        if start > 0 && height >= 2 && !self.groups.contains(&start) {
            if self.groups.contains(&(start + 1)) {
                start += 1;
            } else if let Some(&group) = self.groups.iter().rev().find(|&&g| g < start) {
                self.lines.swap(start, group);
            }
        }
        // Empty headings are useful on their own and can end a page.
        let mut end = start + height;
        if height > 1
            && end < self.len()
            && self.groups.contains(&(end - 1))
            && !self.groups.contains(&end)
        {
            end -= 1;
        }
        self.lines.truncate(end);
        self.lines.drain(..start);
        (self.lines, self.selected.map(|i| i - start))
    }
}
