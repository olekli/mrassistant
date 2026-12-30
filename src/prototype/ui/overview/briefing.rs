use super::super::super::agenda::fits;
use super::*;

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Section {
    Overdue,
    Today,
    Tomorrow,
    Later,
    Undated,
}

impl Section {
    const ALL: [Self; 5] = [
        Self::Overdue,
        Self::Today,
        Self::Tomorrow,
        Self::Later,
        Self::Undated,
    ];

    fn new(today: Option<NaiveDate>, deadline: Option<&str>) -> Self {
        let Some(deadline) = deadline else {
            return Self::Undated;
        };
        let (Some(today), Ok(day)) = (today, deadline.parse::<NaiveDate>()) else {
            return Self::Later;
        };
        match (day - today).num_days() {
            ..0 => Self::Overdue,
            0 => Self::Today,
            1 => Self::Tomorrow,
            _ => Self::Later,
        }
    }

    pub(super) fn label(self) -> &'static str {
        match self {
            Self::Overdue => "Overdue",
            Self::Today => "Due today",
            Self::Tomorrow => "Due tomorrow",
            Self::Later => "Later",
            Self::Undated => "No deadline",
        }
    }

    fn color(self) -> Color {
        match self {
            Self::Overdue => theme::ERROR,
            Self::Today => theme::WHEN,
            Self::Tomorrow => theme::KEY,
            Self::Later | Self::Undated => theme::QUIET,
        }
    }

    fn heading(self, count: usize, width: usize) -> Line<'static> {
        let (title, color) = if count == 0 {
            (format!(" {} · No tasks ", self.label()), theme::QUIET)
        } else {
            (format!(" {} · {count} ", self.label()), self.color())
        };
        let rule = "─".repeat(width.saturating_sub(title.width()));
        Line::from(vec![title.fg(color).bold(), rule.fg(theme::RULE)])
    }
}

pub(super) struct Entry<'a> {
    pub(super) task: &'a Todo,
    pub(super) section: Section,
    pub(super) reason: &'a str,
}

impl App {
    pub(super) fn briefs(&self) -> Vec<Entry<'_>> {
        // The service's attention groups include planned dates and bookings.
        // Only a task's actual deadline determines its section and order here.
        let plan = &self.state.planning;
        let today = plan.today.parse().ok();
        let reasons: HashMap<_, _> = plan.briefing.iter().map(|b| (&b.key, b)).collect();
        let mut entries: Vec<_> = self
            .state
            .todos
            .iter()
            .filter(|t| !t.completed || !t.sync_reviews.is_empty())
            .filter(|t| {
                self.overview
                    .briefing_context
                    .as_ref()
                    .is_none_or(|c| t.context == *c)
            })
            .filter_map(|task| {
                let brief = reasons.get(&task.key);
                if self.overview.attention_only
                    && task.clarification.is_none()
                    && task.sync_reviews.is_empty()
                    && brief.is_none_or(|b| b.group == "Other open work")
                {
                    return None;
                }
                Some(Entry {
                    task,
                    section: Section::new(today, task.deadline.as_deref()),
                    reason: brief.map_or("", |b| b.reason.as_str()),
                })
            })
            .collect();
        entries.sort_unstable_by_key(|entry| {
            let t = entry.task;
            (
                t.deadline.as_deref().unwrap_or("~"),
                t.priority,
                t.scheduled.as_deref().unwrap_or("~"),
                &t.context,
                &t.key,
            )
        });
        entries
    }

    pub(super) fn briefing_index(&self, width: usize) -> Index {
        let mut index = Index::default();
        let plan = &self.state.planning;
        let entries = self.briefs();
        let scope = self
            .overview
            .briefing_context
            .as_deref()
            .unwrap_or("All contexts");
        let count = entries.len();
        let overdue = entries
            .iter()
            .take_while(|b| b.section == Section::Overdue)
            .count();
        let noun = if count == 1 { "task" } else { "tasks" };
        let filter = if self.overview.attention_only {
            " · Attention"
        } else {
            ""
        };
        index.status = format!(" Briefing · {scope}{filter} · {count} {noun}");
        let reviews = entries
            .iter()
            .filter(|e| e.task.clarification.is_some() || !e.task.sync_reviews.is_empty())
            .count();
        if reviews > 0 {
            index.status.push_str(&format!(" · {reviews} to clarify"));
        }
        let late = format!(" · {overdue} overdue");
        if overdue > 0 || index.status.width() + late.width() <= width {
            index.status.push_str(&late);
        }
        let sync = &self.state.status;
        if sync.live.is_some() {
            if let Some(problem) = sync.reader_problem() {
                index.warnings.push(clean(problem));
            }
            if let Some(orders) = self
                .state
                .policies
                .iter()
                .find(|p| p.ledger.as_deref() == Some("orders"))
                && self
                    .overview
                    .briefing_context
                    .as_ref()
                    .is_none_or(|name| name == &orders.name)
            {
                let reminders = self
                    .state
                    .ledger
                    .orders
                    .iter()
                    .flat_map(|o| o.items.iter())
                    .filter(|item| item.reminder)
                    .filter_map(|item| item.return_by.as_deref())
                    .collect::<Vec<_>>();
                if let Some(deadline) = reminders.iter().min() {
                    index.warnings.push(format!(
                        "Returns due · {} · earliest {deadline} · {} → Ledger",
                        reminders.len(),
                        orders.name
                    ));
                }
            }
        } else if sync.reader_problem().is_some() || sync.held > 0 || sync.retry_after.is_some() {
            index.warnings.push(format!(
                "Sync incomplete · {} held · {} queued",
                sync.held, sync.pending
            ));
        } else if sync.pending > 0 {
            index
                .warnings
                .push(format!("{} queued for sync", sync.pending));
        }
        if plan.calendars.iter().any(|c| c.stale) {
            index
                .warnings
                .push("Calendar data incomplete · check Calendar for details".into());
        }

        index.title = brief_row(plan, None, width);
        for section in Section::ALL {
            let group = entries.iter().filter(|entry| entry.section == section);
            index
                .rows
                .group(section.heading(group.clone().count(), width));
            for entry in group {
                index.rows.push(
                    brief_row(plan, Some(entry), width),
                    self.overview.briefs.key() == Some(&entry.task.key),
                );
            }
        }
        index
    }

    pub(super) fn briefing_lines(&self, width: usize) -> Vec<Line<'static>> {
        let Some(t) = self.overview_task() else {
            return vec![
                if self.overview.attention_only {
                    "No tasks need attention. Use :filter all for all open work."
                } else {
                    "No open tasks in this view."
                }
                .into(),
            ];
        };
        let mut path = vec![t.context.clone()];
        if let Some(project) = &t.project {
            path.push(project.clone());
        }
        if let Some(parent) = &t.parent {
            path.push(
                self.task_for_key(parent)
                    .map_or_else(|| parent.clone(), |p| p.title.clone()),
            );
        }
        let mut lines = vec![
            Line::from(vec![
                format!("[{}]  ", clean(&t.key)).fg(theme::KEY),
                clean(&t.title).bold(),
            ]),
            Line::from(vec![
                format!("P{}  ", t.priority).fg(theme::LABEL),
                clean(&path.join(" / ")).into(),
            ]),
        ];
        if t.completed {
            lines.push("✓ Completed · review pending".fg(theme::WHEN).into());
        }
        self.clarification_lines(t, &mut lines, width);
        let plan = &self.state.planning;
        if let Some(brief) = plan.briefing.iter().find(|b| b.key == t.key)
            && (self.overview.attention_only || brief.reason == "Reserved today")
        {
            lines.push(body::highlight(&brief.reason).into());
        }
        let planned = detail_date(plan, t.scheduled.as_deref());
        let due = detail_date(plan, t.deadline.as_deref());
        let dates = format!("Planned {planned}   ·   Deadline {due}");
        if dates.width() <= width {
            lines.push(body::highlight(&dates).into());
        } else {
            lines.extend([header("Planned", &planned), header("Deadline", &due)]);
        }
        let planning = self.task_planning_lines(t);
        if planning.is_empty() {
            lines.push("No time reserved".into());
        } else {
            lines.extend(planning);
        }
        if !t.checklist.is_empty() {
            let done = t.checklist.iter().filter(|item| item.done).count();
            lines.push(header(
                "Checklist",
                &format!("{done}/{} complete", t.checklist.len()),
            ));
        }
        if !t.summary.is_empty() {
            lines.push(body::highlight(&t.summary).into());
        }
        if let Some(note) = &t.note {
            lines.push(header("Note", note));
        }
        for note in &t.notes {
            lines.push(header("Mail note", note));
        }
        lines
    }

    pub(in super::super) fn upcoming_blocks(&self, task: &Todo) -> Vec<&Event> {
        let plan = &self.state.planning;
        let mut blocks: Vec<_> = plan
            .events
            .iter()
            .filter(|e| e.kind == "block" && e.task.as_ref() == Some(&task.key) && e.end > plan.now)
            .collect();
        blocks.sort_by_key(|e| &e.start);
        blocks
    }

    pub(in super::super) fn task_planning_lines(&self, task: &Todo) -> Vec<Line<'static>> {
        let plan = &self.state.planning;
        let mut lines = Vec::new();
        if let Some(w) = plan.windows.get(&task.key) {
            let mode = match w.mode.as_str() {
                "once" => "One-off",
                "prefer" => "Prefer",
                _ => "Only",
            };
            let mut fields = vec![
                format!("{} {}", mode, w.names.join(" or "))
                    .trim_end()
                    .to_owned(),
            ];
            if let Some(start) = &w.from {
                fields.push(format!("from {start}"));
            }
            if let Some(end) = &w.until {
                fields.push(format!("until {end}"));
            }
            fields.push(format!("{} min", w.minutes));
            lines.push(header("Window", &fields.join(" · ")));
        }
        let blocks = self.upcoming_blocks(task);
        if let Some(first) = blocks.first() {
            let end = if first.start.get(..10) == first.end.get(..10) {
                first.end.get(11..).unwrap_or(&first.end)
            } else {
                &first.end
            };
            let more = if blocks.len() > 1 {
                format!("  +{}", blocks.len() - 1)
            } else {
                String::new()
            };
            lines.push(header(
                "Reserved",
                &format!(
                    "{}–{}  ·  {}{more}  ·  :calendar",
                    first.start.replace('T', " "),
                    end,
                    first.calendar
                ),
            ));
            for block in blocks {
                if let Some(problem) = self.block_warning(task, block) {
                    lines.push(
                        format!("! {} · {}", clean(&block.start), clean(&problem))
                            .fg(theme::ERROR)
                            .into(),
                    );
                    break;
                }
            }
        } else if !lines.is_empty() {
            lines.push("No time reserved".into());
        }
        lines
    }

    pub(super) fn block_warning(&self, task: &Todo, block: &Event) -> Option<String> {
        let plan = &self.state.planning;
        if block.kind != "block" || block.start < plan.now || task.completed {
            return None;
        }
        fits(plan, task, block, Some(&block.id))
            .err()
            .map(|e| e.to_string())
    }
}

fn brief_row(plan: &Planning, entry: Option<&Entry<'_>>, width: usize) -> Line<'static> {
    let context = (width / 5).clamp(4, 14);
    let pri = if width >= 26 { 5 } else { 0 };
    let deadline = if width >= 40 { 12 } else { 0 };
    let planned = if width >= 68 { 13 } else { 0 };
    let title = width.saturating_sub(2 + context + pri + planned + deadline);
    let cells = |owner: &str, priority: &str, name: &str, start: &str, due: &str| {
        let mut line = Line::from(format!(
            "  {}{}",
            field(owner, context),
            field(priority, pri),
        ));
        let badge = entry.map_or("", |e| e.task.clarification_badge(title));
        if !badge.is_empty() {
            line.push_span(badge.fg(theme::WHEN).bold());
        }
        line.push_span(field(name, title - badge.width()));
        line.push_span(field(start, planned));
        let date = field(due, deadline);
        if let Some(e) = entry {
            line.push_span(date.fg(e.section.color()));
        } else {
            line.push_span(date);
        }
        line
    };
    let Some(entry) = entry else {
        return cells("Context", "Pri", "Task", "Planned", "Deadline");
    };
    let t = entry.task;
    cells(
        &t.context,
        &format!("P{}", t.priority),
        &t.title,
        &short_date(plan, t.scheduled.as_deref()),
        &short_date(plan, t.deadline.as_deref()),
    )
}

fn short_date(plan: &Planning, date: Option<&str>) -> String {
    let Some(value) = date else {
        return "—".into();
    };
    let Some(day) = value.get(..10).and_then(|d| d.parse::<NaiveDate>().ok()) else {
        return value.to_owned();
    };
    if let Ok(today) = plan.today.parse::<NaiveDate>() {
        match (day - today).num_days() {
            -1 => return "Yesterday".into(),
            0 => return value.get(11..16).unwrap_or("Today").into(),
            1 => return "Tomorrow".into(),
            _ => (),
        }
    }
    let format = if value.get(..4) == plan.today.get(..4) {
        "%-d %b"
    } else {
        "%-d %b %Y"
    };
    day.format(format).to_string()
}

// Keep any zone or numeric offset recorded on a task. A display timezone
// determines "today" but doesn't change the meaning of a planned date.
fn detail_date(plan: &Planning, date: Option<&str>) -> String {
    let Some(value) = date else {
        return "—".into();
    };
    let Some(day) = value.get(..10).and_then(|d| d.parse::<NaiveDate>().ok()) else {
        return clean(value);
    };
    let format = if value.get(..4) == plan.today.get(..4) {
        "%a %-d %b"
    } else {
        "%a %-d %b %Y"
    };
    let mut label = day.format(format).to_string();
    let mut tail = clean(&value[10..]);
    if tail.starts_with('T') {
        tail.replace_range(..1, " ");
        if tail.get(6..9) == Some(":00") && !tail[9..].starts_with('.') {
            tail.replace_range(6..9, "");
        }
    }
    label.push_str(&tail);
    label
}
