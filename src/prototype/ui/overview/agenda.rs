use super::*;
use chrono::Days;

// The same occurrence can have one row per day. The cursor includes the
// local day, while linked operations always act on the provider occurrence.
pub(super) struct Appointment<'a> {
    day: NaiveDate,
    pub(super) event: &'a Event,
}

impl Appointment<'_> {
    fn key(&self) -> String {
        format!("{}/{}", self.day, self.event.id)
    }
}

fn overlaps_day(event: &Event, day: NaiveDate) -> bool {
    event.start < format!("{}T00:00", day.succ_opt().unwrap_or(day))
        && event.end > format!("{day}T00:00")
}

fn appointment(event: &Event) -> bool {
    !matches!(event.kind.as_str(), "window" | "blocked" | "cancelled")
}

fn busy(event: &Event) -> bool {
    appointment(event) && event.kind != "free"
}

fn clashes<'a>(plan: &'a Planning, event: &'a Event) -> impl Iterator<Item = &'a Event> {
    // A display filter does not remove a scheduling conflict.
    plan.events.iter().filter(move |other| {
        busy(event)
            && busy(other)
            && event.id != other.id
            && event.start < other.end
            && event.end > other.start
    })
}

fn source<'a>(plan: &'a Planning, e: &Event) -> Option<&'a Calendar> {
    plan.calendars.iter().find(|c| c.name == e.calendar)
}

fn date_of(value: &str) -> Option<NaiveDate> {
    value.get(..10)?.parse().ok()
}

fn clock(value: &str) -> &str {
    value.get(11..16).unwrap_or("")
}

fn times(event: &Event, date: NaiveDate) -> String {
    if event.all_day {
        return "All day".into();
    }
    let from = if date_of(&event.start) == Some(date) {
        clock(&event.start)
    } else {
        "    ←"
    };
    let to = if date_of(&event.end) == Some(date) {
        clock(&event.end)
    } else if clock(&event.end) == "00:00" && date_of(&event.end) == date.succ_opt() {
        "24:00"
    } else {
        "→"
    };
    format!("{from}–{to}")
}

impl App {
    fn start_date(&self) -> Option<NaiveDate> {
        self.overview
            .start
            .or_else(|| date_of(&self.state.planning.today))
    }

    fn week(&self) -> impl Iterator<Item = NaiveDate> {
        let start = self.start_date();
        (0..7).filter_map(move |n| start?.checked_add_days(Days::new(n)))
    }

    fn calendar_visible(&self, event: &Event) -> bool {
        self.overview
            .calendar
            .as_ref()
            .is_none_or(|name| event.calendar == *name)
            && self
                .overview
                .calendar_context
                .as_ref()
                .is_none_or(|context| {
                    source(&self.state.planning, event)
                        .is_some_and(|cal| cal.contexts.contains(context))
                })
    }

    pub(in super::super) fn searchable_events(&self) -> impl Iterator<Item = &Event> {
        self.state.planning.events.iter().filter(|e| appointment(e))
    }

    pub(super) fn appointments(&self) -> Vec<Appointment<'_>> {
        let mut rows = vec![];
        for day in self.week() {
            for event in self.searchable_events() {
                if self.calendar_visible(event) && overlaps_day(event, day) {
                    rows.push(Appointment { day, event });
                }
            }
        }
        rows.sort_by_key(|a| (a.day, !a.event.all_day, &a.event.start, &a.event.id));
        rows
    }

    pub(super) fn step_calendar(&mut self, delta: isize) {
        let events = self.appointments();
        let now = &self.state.planning.now;
        let initial = if self.overview.start.is_some() {
            0
        } else {
            events
                .iter()
                .position(|a| !a.event.all_day && &a.event.end > now)
                .unwrap_or_default()
        };
        let keys: Vec<_> = events.iter().map(Appointment::key).collect();
        let cursor = &mut self.overview.appointments;
        // The occurrence ID survives an external move to a new date. If
        // the selected day still exists in a multi-day span prefer it.
        if let Some(selected) = cursor.key()
            && !keys.iter().any(|key| key == selected)
            && let Some((_, id)) = selected.split_once('/')
            && let Some(key) = keys
                .iter()
                .find(|k| k.split_once('/').is_some_and(|(_, k)| k == id))
        {
            cursor.keys[cursor.position] = key.clone();
        }
        cursor.step(keys, initial, delta);
        if delta != 0 {
            self.overview.jump_from_selection = true;
        }
    }

    pub(in super::super) fn overview_event(&self) -> Option<&Event> {
        let (_, id) = self.overview.appointments.key()?.split_once('/')?;
        self.state.planning.events.iter().find(|e| e.id == id)
    }

    pub(in super::super) fn overview_select_event(&mut self, id: &str) {
        let Some(event) = self.state.planning.events.iter().find(|e| e.id == id) else {
            return;
        };
        if !self.calendar_visible(event) {
            self.overview.calendar = None;
            self.overview.calendar_context = None;
        }
        if !self.week().any(|d| overlaps_day(event, d)) {
            self.overview.start = date_of(&event.start);
        }
        self.step_calendar(0);
        let cursor = &mut self.overview.appointments;
        if let Some(pos) = cursor
            .keys
            .iter()
            .position(|key| key.split_once('/').is_some_and(|(_, k)| k == id))
        {
            cursor.position = pos;
            self.overview.jump_from_selection = true;
        }
        self.scroll = 0;
    }

    fn start_week(&mut self, start: Option<NaiveDate>) {
        self.overview.start = start;
        self.overview.jump_from_selection = false;
        self.overview.appointments.reset();
        self.scroll = 0;
        self.detail = false;
        self.step_calendar(0);
    }

    pub(in super::super) fn overview_day(&mut self, delta: i64) {
        let Some(start) = self.start_date() else {
            return;
        };
        // Day jumps can land on days without appointments. Keep stepping
        // from that day until the user moves to a different agenda row.
        let cursor = &self.overview.appointments;
        let day = cursor
            .key()
            .filter(|_| self.overview.jump_from_selection)
            .and_then(date_of)
            .unwrap_or(start);
        if let Some(next) =
            chrono::Duration::try_days(delta).and_then(|d| day.checked_add_signed(d))
            && valid_start(next)
        {
            self.start_week(Some(next));
        }
    }

    pub(in super::super) fn overview_date(&mut self, arg: &str) -> Result<()> {
        let arg = arg.trim();
        if arg.eq_ignore_ascii_case("today") {
            self.start_week(None);
        } else {
            let date = arg
                .parse::<NaiveDate>()
                .ok()
                .filter(|&day| valid_start(day) && day.to_string() == arg)
                .ok_or_else(|| anyhow::anyhow!("Use :date YYYY-MM-DD or :date today"))?;
            self.start_week(Some(date));
        }
        Ok(())
    }

    pub(super) fn agenda_index(&self, width: usize) -> Index {
        let plan = &self.state.planning;
        let mut index = Index::default();
        for cal in plan.calendars.iter().filter(|c| c.stale) {
            let last = if cal.last_success.is_empty() {
                "unavailable".into()
            } else {
                format!("last sync {}", cal.last_success.replace('T', " "))
            };
            let warning = if self.state.page.is_some() {
                "Calendar unavailable"
            } else {
                "Availability incomplete"
            };
            index
                .warnings
                .push(format!("{warning} · {} · {last}", cal.name));
        }
        let Some(first) = self.start_date() else {
            index.status = " Calendar · All contexts".into();
            return index;
        };
        let scope = self
            .overview
            .calendar_context
            .as_deref()
            .unwrap_or("All contexts");
        let filter = self
            .overview
            .calendar
            .as_ref()
            .map(|name| format!(" · {}", clean(name)))
            .unwrap_or_default();
        let last = self.week().last().unwrap_or(first);
        let windows = if self.overview.windows {
            " · Windows"
        } else {
            ""
        };
        index.status = format!(" Calendar · {scope}{filter}{windows}");
        if self.state.slack_preview {
            index.status.push_str(" · Sample appointments");
        } else if self.state.page.is_some() {
            index.status.push_str(" · iCloud read-only");
        }
        let range = format!(" · {}–{}", first.format("%-d %b"), last.format("%-d %b %Y"));
        let zone = format!(" · {}", clean(&plan.timezone));
        if index.status.width() + range.width() <= width {
            index.status.push_str(&range);
            if index.status.width() + zone.width() <= width {
                index.status.push_str(&zone);
            }
        } else {
            index
                .status
                .push_str(&format!(" · {}", first.format("%-d %b")));
        }
        index.title = agenda_row(plan, None, width, false);
        let events = self.appointments();
        let next = events
            .iter()
            .position(|a| !a.event.all_day && a.event.start > plan.now && busy(a.event));
        for day in self.week() {
            let today = date_of(&plan.today) == Some(day);
            let mut heading = format!(" {}", day.format("%a %-d %b"));
            if today {
                heading.push_str(&format!("  ·  Today  ·  now {}", clock(&plan.now)));
            }
            if !events.iter().any(|a| a.day == day) {
                heading.push_str(if index.warnings.is_empty() && !self.disconnected {
                    "  ·  No appointments"
                } else {
                    "  ·  No cached appointments"
                });
            }
            index.rows.group(
                if today {
                    heading.fg(theme::WHEN)
                } else {
                    heading.fg(theme::LABEL)
                }
                .bold()
                .into(),
            );
            if self.overview.windows {
                for e in plan.events.iter().filter(|e| {
                    matches!(e.kind.as_str(), "window" | "blocked") && overlaps_day(e, day)
                }) {
                    let label = if e.kind == "blocked" {
                        "Blocked"
                    } else {
                        "Window"
                    };
                    index.rows.push(
                        format!("   {}  {label} · {}", times(e, day), clean(&e.title))
                            .dim()
                            .into(),
                        false,
                    );
                }
            }
            for (i, row) in events.iter().enumerate().filter(|(_, row)| row.day == day) {
                let selected = self.overview.appointments.key() == Some(row.key().as_str());
                index.rows.push(
                    agenda_row(plan, Some(row), width, Some(i) == next),
                    selected,
                );
            }
        }
        index
    }

    pub(super) fn appointment_lines(&self) -> Vec<Line<'static>> {
        let plan = &self.state.planning;
        let Some(event) = self.overview_event() else {
            let hint = if plan.calendars.is_empty() {
                "No calendar data available."
            } else if self.overview.calendar.is_some() || self.overview.calendar_context.is_some() {
                "No matching appointments. Use :filter all to clear the filter."
            } else {
                "No appointments in this range. Use :date YYYY-MM-DD to jump."
            };
            return vec![hint.into()];
        };
        let owners = source(plan, event)
            .map(|cal| cal.contexts.join(", "))
            .unwrap_or_default();
        let kind = match event.kind.as_str() {
            "free" => "Free",
            "block" => "Reserved",
            _ => "Busy",
        };
        let mut lines = vec![
            Line::from(vec![
                clean(&event.title).bold(),
                format!("  ·  {kind}").fg(theme::KEY),
            ]),
            header("Calendar", &format!("{}  ·  {owners}", event.calendar)),
            header("When", &duration_label(event, &plan.timezone)),
        ];
        if let Some(problem) = clashes(plan, event).next() {
            lines.push(
                format!(
                    "! Overlaps {} · {}",
                    clean(&problem.title),
                    clean(&problem.calendar)
                )
                .fg(theme::ERROR)
                .into(),
            );
        }
        if !event.location.is_empty() {
            lines.push(header("Location", &event.location));
        }
        if event.recurring {
            lines.push(header("Recurs", "Yes"));
        }
        if event.travel > 0 {
            lines.push(header(
                "Travel",
                &format!("{} min before and after", event.travel),
            ));
        }
        if let Some(t) = self.overview_task() {
            lines.push(header(
                "Task",
                &format!("[{}] {} · {}", t.key, t.context, t.title),
            ));
            lines.push(header("Deadline", t.deadline.as_deref().unwrap_or("—")));
            if let Some(problem) = self.block_warning(t, event) {
                lines.push(format!("! {}", clean(&problem)).fg(theme::ERROR).into());
            }
        } else if let Some(key) = &event.task {
            lines.push(header("Task", key));
        }
        lines
    }
}

fn valid_start(day: NaiveDate) -> bool {
    day.to_string().len() == 10
        && day
            .checked_add_days(Days::new(7))
            .is_some_and(|d| d.to_string().len() == 10)
}

fn duration_label(e: &Event, timezone: &str) -> String {
    if e.all_day
        && let (Some(first), Some(end)) = (date_of(&e.start), date_of(&e.end))
    {
        let last = end.pred_opt().unwrap_or(first);
        let dates = if first == last {
            first.to_string()
        } else {
            format!("{first}–{last}")
        };
        return format!("All day · {dates} · {timezone}");
    }
    let end = if date_of(&e.start) == date_of(&e.end) {
        clock(&e.end)
    } else {
        &e.end
    };
    format!(
        "{}–{} · {timezone}",
        e.start.replace('T', " "),
        end.replace('T', " ")
    )
}

fn agenda_row(
    plan: &Planning,
    entry: Option<&Appointment<'_>>,
    width: usize,
    next: bool,
) -> Line<'static> {
    let owner = if width >= 50 { 14 } else { 0 };
    let cal = if width >= 78 { 18 } else { 0 };
    let when = if width >= 30 { 14 } else { 6 };
    let tag = if width >= 38 { 6 } else { 2 };
    let title = width.saturating_sub(2 + tag + when + owner + cal);
    let Some(row) = entry else {
        return Line::from(format!(
            "  {}{}{}{}{}",
            field("", tag),
            field("Time", when),
            field("Context", owner),
            field("Calendar", cal),
            field("Appointment", title)
        ));
    };
    let event = row.event;
    let marker = if next {
        if tag == 6 { "Next" } else { "›" }
    } else if !event.all_day
        && event.start <= plan.now
        && plan.now < event.end
        && date_of(&plan.now) == Some(row.day)
    {
        if tag == 6 { "Now" } else { "•" }
    } else {
        ""
    };
    let warn = if clashes(plan, event).any(|e| overlaps_day(e, row.day)) {
        "! "
    } else {
        "  "
    };
    let contexts = source(plan, event)
        .map(|c| c.contexts.join("+"))
        .unwrap_or_default();
    let mut name = if event.kind == "block" {
        "↳ ".into()
    } else {
        String::new()
    };
    name.push_str(&event.title);
    Line::from(vec![
        warn.fg(theme::ERROR),
        field(marker, tag).fg(theme::KEY),
        field(&times(event, row.day), when).into(),
        field(&contexts, owner).into(),
        field(&event.calendar, cal).into(),
        field(&name, title).into(),
    ])
}
