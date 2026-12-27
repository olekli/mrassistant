use super::*;

fn stamp(raw: &str) -> String {
    raw.replace('T', " ")
}

fn times(start: &str, end: &str) -> String {
    let next = if start.get(..10) != end.get(..10) {
        "+1"
    } else {
        ""
    };
    format!(
        "{}–{}{next}",
        start.get(11..16).unwrap_or("—"),
        end.get(11..16).unwrap_or("—")
    )
}

fn day(raw: &str) -> String {
    date(raw)
        .map(|d| d.format("%a %d %b").to_string())
        .unwrap_or_default()
}

fn label(name: &str, value: &str) -> Line<'static> {
    Line::from(vec![
        format!("  {name:<12}").fg(theme::LABEL),
        clean(value).into(),
    ])
}

fn after_deadline(task: &Todo, event: &Event) -> bool {
    task.deadline.as_ref().is_some_and(|deadline| {
        if deadline.len() == 10 {
            // Finishing at midnight is still within the preceding day.
            let last = minute(&event.end)
                .ok()
                .map(|end| (end - TimeDelta::minutes(1)).date());
            last.zip(date(deadline).ok())
                .is_some_and(|(last, due)| last > due)
        } else {
            event.end > *deadline
        }
    })
}

fn stale(plan: &Planning) -> Option<String> {
    let entries = plan
        .calendars
        .iter()
        .filter(|c| c.stale)
        .map(|c| {
            let when = if c.last_success.is_empty() {
                "never".into()
            } else {
                stamp(&c.last_success)
            };
            format!("{} (last sync {when})", clean(&c.name))
        })
        .collect::<Vec<_>>();
    (!entries.is_empty()).then(|| format!("Availability incomplete · {}", entries.join(", ")))
}

impl Editor {
    fn draw(&self, frame: &mut Frame, area: Rect) {
        if area.is_empty() {
            return;
        }
        let prompt = match self.field {
            Field::Names => "Find",
            Field::Minutes => "Minutes",
            Field::Title => "Title",
            Field::Start => "Start",
            Field::From => "Earliest",
            Field::Until => "Latest",
            _ => unreachable!(),
        };
        let prefix = format!(" {prompt}  ");
        let cursor = (prefix.width() + self.text[..self.cursor].width()) as u16;
        let skip = cursor.saturating_sub(area.width - 1);
        let mut text = clean(&self.text).into();
        if self.replace {
            text = Span::raw(clean(&self.text)).reversed();
        }
        let row = Line::from(vec![prefix.fg(theme::LABEL), text]);
        frame.render_widget(Paragraph::new(row).scroll((0, skip)), area);
        frame.set_cursor_position((area.x + (cursor - skip), area.y));
    }

    fn names(&self, frame: &mut Frame, area: Rect, plan: &Planning, selection: Style) {
        let [title, list] =
            Layout::vertical([Constraint::Length(1), Constraint::Min(0)]).areas(area);
        let chosen = if self.selected.is_empty() {
            "Choose one or more windows".into()
        } else {
            format!("Selected   {}", clean(&self.selected.join("  ·  ")))
        };
        frame.render_widget(
            Paragraph::new(format!("  {chosen}")).fg(theme::LABEL),
            title,
        );
        let choices = self.choices(plan);
        if choices.is_empty() {
            frame.render_widget(Paragraph::new("  No matching window"), list);
            return;
        }
        let items = choices.iter().map(|name| {
            let mark = if self.selected.iter().any(|n| n == name) {
                "x"
            } else {
                " "
            };
            let next = plan
                .events
                .iter()
                .find(|e| e.kind == "window" && e.title == *name && e.end > plan.now)
                .map(|e| format!("{}  {}", day(&e.start), times(&e.start, &e.end)))
                .unwrap_or_default();
            format!("  [{mark}]  {:<18}  {next}", clean(name))
        });
        frame.render_stateful_widget(
            List::new(items).highlight_style(selection),
            list,
            &mut ListState::default().with_selected(Some(self.index)),
        );
    }
}

impl Dialog {
    fn hints(&self, width: u16) -> (&'static str, &'static str) {
        if self.submitted {
            return (
                "Enter retry same request   Esc close",
                "No receipt yet. Check Calendar before booking again.",
            );
        }
        if let Some(editor) = &self.editor {
            let hint = match editor.field {
                Field::From | Field::Until => "YYYY-MM-DD [HH:MM]   Ctrl-u clear",
                Field::Start => "YYYY-MM-DD HH:MM   or HH:MM on selected day",
                Field::Minutes => "1–1440 minutes   Ctrl-u clear",
                Field::Title => "Type to replace · ←/→ edit · Ctrl-u clear",
                Field::Names => {
                    return (
                        "Tab toggle   Enter accept   Esc back",
                        "Type to filter   ↑/↓ select   Ctrl-u clear",
                    );
                }
                _ => unreachable!(),
            };
            return ("Enter apply   Esc back", hint);
        }
        match self.page {
            Page::Window(_) if width < 60 => (
                "h/l mode  j/k field  s save  Esc back",
                "Enter edit  n names  f/u bounds  d minutes",
            ),
            Page::Window(_) => (
                "h/l mode   j/k field   Enter edit   s save   Esc cancel",
                "n names   f earliest   u latest   d duration",
            ),
            Page::Preview if self.draft.action == "remove" => {
                ("Enter remove block   Esc cancel", "")
            }
            Page::Preview => (
                "Enter confirm   Esc back",
                "t title   c calendar   m start   d duration",
            ),
            Page::Slots if width < 60 => (
                "Enter preview  j/k move  +/- week  Esc back",
                "m time  d min  c calendar  t title  a hours",
            ),
            Page::Slots => (
                "Enter preview   j/k move   +/- week   Esc cancel",
                "m time   d duration   c calendar   t title   a availability",
            ),
        }
    }

    fn window(
        &self,
        frame: &mut Frame,
        area: Rect,
        plan: &Planning,
        selection: Style,
        focus: Field,
    ) {
        let window = self.draft.window.as_ref().unwrap();
        let fields = fields(&window.mode);
        let roomy = area.height as usize >= fields.len() + 4;
        let [intro, list, hint] = Layout::vertical([
            Constraint::Length(if roomy { 2 } else { 0 }),
            Constraint::Min(0),
            Constraint::Length(if roomy { 2 } else { 0 }),
        ])
        .areas(area);
        frame.render_widget(
            Paragraph::new(format!(
                "  {}   ·   Changes apply to the next :block",
                clean(&plan.timezone)
            ))
            .fg(theme::LABEL),
            intro,
        );
        let rows = fields.iter().map(|field| {
            let (label, value) = match field {
                Field::Mode => {
                    let modes = MODES
                        .iter()
                        .map(|(key, name)| {
                            if *key == window.mode {
                                format!("[{name}]")
                            } else {
                                name.to_string()
                            }
                        })
                        .collect::<Vec<_>>()
                        .join("   ");
                    (
                        "Mode",
                        if modes.width() + 16 <= list.width as usize {
                            modes
                        } else {
                            format!("‹  {}  ›", mode_name(&window.mode))
                        },
                    )
                }
                Field::Names if window.names.is_empty() => ("Windows", "n  Choose names…".into()),
                Field::Names => ("Windows", clean(&window.names.join("  or  "))),
                Field::From | Field::Until => {
                    let (label, bound) = if *field == Field::From {
                        ("Earliest", &window.from)
                    } else {
                        ("Latest", &window.until)
                    };
                    let empty = if window.mode == "once" {
                        "Required"
                    } else {
                        "No limit"
                    };
                    (
                        label,
                        bound.as_deref().map_or_else(|| empty.to_string(), stamp),
                    )
                }
                Field::Minutes => ("Duration", format!("{} min", self.minutes)),
                Field::Save => (
                    "",
                    if window.mode.is_empty() {
                        "Clear window"
                    } else {
                        "Save window"
                    }
                    .into(),
                ),
                _ => unreachable!(),
            };
            format!("  {label:<12}{value}")
        });
        let index = fields.iter().position(|f| *f == focus);
        frame.render_stateful_widget(
            List::new(rows).highlight_style(selection),
            list,
            &mut ListState::default().with_selected(index),
        );
        let help = match window.mode.as_str() {
            "only" => "The whole block must fit in one selected window.",
            "prefer" => "Offer matches first, then other availability windows.",
            "once" => "Set a single interval using the earliest start and latest finish.",
            _ => "Pick any free time. Existing reservations stay in place.",
        };
        frame.render_widget(
            Paragraph::new(format!("  {help}")).wrap(Wrap { trim: false }),
            hint,
        );
    }

    fn empty(&self, task: &Todo, plan: &Planning) -> String {
        if let Some(problem) = stale(plan) {
            return problem;
        }
        if let Some(due) = task.deadline.as_deref().and_then(|s| date(s).ok())
            && let Ok(today) = date(&plan.today)
            && (due < today || (self.first <= today && due < self.first + TimeDelta::days(7)))
        {
            return "No slot before the deadline".into();
        }
        if plan.windows.contains_key(&task.key) {
            "No matching window this week".into()
        } else {
            "No free slot this week".into()
        }
    }

    fn slots(&self, frame: &mut Frame, area: Rect, task: &Todo, plan: &Planning, selection: Style) {
        let event = self.draft.event.as_ref().unwrap();
        let w = plan.windows.get(&task.key);
        let rule = w.map_or_else(
            || "Manual".to_string(),
            |w| {
                format!("{} {}", mode_name(&w.mode), clean(&w.names.join(" / ")))
                    .trim()
                    .to_owned()
            },
        );
        let due = task.deadline.as_deref().unwrap_or("—");
        let range = format!(
            "{}–{}",
            self.first.format("%d %b"),
            (self.first + TimeDelta::days(6)).format("%d %b")
        );
        let head = if area.width >= 70 {
            format!(
                "  {rule}   ·   {} min   ·   Deadline {}   ·   {}",
                self.minutes,
                clean(due),
                clean(&plan.timezone)
            )
        } else {
            format!("  {rule}   {}m   Due {}", self.minutes, clean(due))
        };
        let [summary, destination, body] = Layout::vertical([
            Constraint::Length(u16::from(area.height >= 3)),
            Constraint::Length(u16::from(area.height >= 4)),
            Constraint::Min(0),
        ])
        .areas(area);
        frame.render_widget(Paragraph::new(head), summary);
        frame.render_widget(
            Paragraph::new(format!(
                "  {}   ·   {}   ·   {}",
                clean(&event.calendar),
                range,
                clean(&event.title)
            ))
            .fg(theme::LABEL),
            destination,
        );
        let [choices, commitments] = if body.width >= 92 {
            Layout::horizontal([Constraint::Percentage(54), Constraint::Percentage(46)]).areas(body)
        } else {
            let height = if body.height >= 10 {
                (body.height / 3).min(7)
            } else {
                0
            };
            Layout::vertical([Constraint::Min(0), Constraint::Length(height)]).areas(body)
        };
        if self.slots.is_empty() {
            let message = vec![
                format!("  {}", self.empty(task, plan))
                    .fg(theme::ERROR)
                    .into(),
                Line::from("  +/- week   d duration   Esc then :window"),
            ];
            frame.render_widget(Paragraph::new(message).wrap(Wrap { trim: false }), choices);
        } else {
            let items = self.slots.iter().map(|slot| {
                let fallback = if slot.fallback { "Alternative · " } else { "" };
                format!(
                    "  {}  {}   {fallback}{}",
                    day(&slot.start),
                    times(&slot.start, &slot.end),
                    clean(&slot.label)
                )
            });
            frame.render_stateful_widget(
                List::new(items).highlight_style(selection),
                choices,
                &mut ListState::default().with_selected(Some(self.index)),
            );
        }
        if commitments.is_empty() {
            return;
        }
        let chosen = self
            .slots
            .get(self.index)
            .and_then(|s| date(&s.start).ok())
            .unwrap_or(self.first);
        let start = format!("{chosen}T00:00");
        let end = format!("{}T00:00", chosen + TimeDelta::days(1));
        let mut rows = vec![
            Line::from(format!(
                "  {}   ·   {}",
                chosen.format("%a %d %b"),
                if self.show_windows {
                    "Busy & availability"
                } else {
                    "Commitments"
                }
            ))
            .fg(theme::LABEL),
        ];
        for e in plan.events.iter().filter(|e| {
            !matches!(e.kind.as_str(), "cancelled" | "free")
                && (self.show_windows || e.kind != "window")
                && Some(e.id.as_str()) != self.except()
                && e.end > start
                && e.start < end
        }) {
            let time = if e.all_day {
                "All day".into()
            } else {
                times(&e.start, &e.end)
            };
            let travel = if e.travel > 0 {
                format!(" ±{}m", e.travel)
            } else {
                String::new()
            };
            let line = Line::from(format!("  {time}{travel}  {}", clean(&e.title)));
            rows.push(match e.kind.as_str() {
                "window" => line.fg(theme::REQUEST),
                "blocked" => line.fg(theme::ERROR),
                _ => line,
            });
        }
        if rows.len() == 1 {
            rows.push("  No commitments".into());
        }
        if rows.len() > commitments.height as usize && commitments.height > 1 {
            let at = commitments.height as usize - 1;
            rows[at] = format!("  + {} more in Calendar", rows.len() - at).into();
        }
        frame.render_widget(Paragraph::new(rows), commitments);
    }

    fn preview_rows(&self, plan: &Planning, task: &Todo, area: Rect) -> Vec<Line<'static>> {
        let height = area.height;
        let e = self.draft.event.as_ref().unwrap();
        let end = if e.start.get(..10) == e.end.get(..10) {
            e.end.get(11..).unwrap_or("—").into()
        } else {
            stamp(&e.end)
        };
        let when = format!("{}–{end}  ·  {} min", stamp(&e.start), self.minutes);
        let status = if self.draft.action == "remove" {
            "  Remove this block only. The task stays unchanged.".fg(theme::ERROR)
        } else if let Some(problem) = stale(plan) {
            format!("  {problem}").fg(theme::ERROR)
        } else if let Err(problem) = self.validate_preview(plan, task) {
            format!("  {}", clean(&problem.to_string())).fg(theme::ERROR)
        } else if after_deadline(task, e) {
            format!(
                "  After deadline {}. Enter to reserve anyway.",
                clean(task.deadline.as_deref().unwrap())
            )
            .fg(theme::ERROR)
        } else {
            "  No calendar conflicts".fg(theme::KEY)
        };
        let mut rows = vec![
            label("When", &when),
            label("Calendar", &format!("{}  ·  {}", e.calendar, plan.timezone)),
        ];
        let width = usize::from(area.width.saturating_sub(14).max(1));
        let mut remaining = clean(&e.title);
        for i in 0..height.saturating_sub(3).max(1) {
            let visible = clip(&remaining, width);
            let heading = if i == 0 { "Title" } else { "" };
            if visible == remaining || i + 1 == height.saturating_sub(3) || width < 3 {
                rows.push(label(heading, &visible));
                break;
            }
            let split = visible.strip_suffix('…').unwrap().len();
            rows.push(label(heading, &remaining[..split]));
            remaining.drain(..split);
        }
        if height as usize >= rows.len() + 4 {
            rows.push(label("Deadline", task.deadline.as_deref().unwrap_or("—")));
            rows.push(Line::default());
            rows.insert(0, Line::default());
        }
        if height < 4 {
            rows.insert(0, status.into());
        } else {
            rows.push(status.into());
        }
        if height as usize >= rows.len() + 2 && self.draft.action != "remove" {
            rows.push(Line::default());
            rows.push("  Only the title and time go on the calendar.".into());
        }
        rows
    }
}

impl App {
    pub(in super::super) fn render_reserve(&self, frame: &mut Frame, area: Rect) {
        let dialog = self.reserve.as_ref().unwrap();
        let Some(task) = self.state.todos.iter().find(|t| t.key == dialog.draft.key) else {
            return;
        };
        let plan = &self.state.planning;
        let (first, second) = dialog.hints(area.width);
        let [heading, content, notice, extra, hint, input] = Layout::vertical([
            Constraint::Length(u16::from(area.height >= 5)),
            Constraint::Min(1),
            Constraint::Length(u16::from(!self.notice.is_empty())),
            Constraint::Length(u16::from(!second.is_empty() && area.height >= 8)),
            Constraint::Length(1),
            Constraint::Length(u16::from(dialog.editor.is_some())),
        ])
        .areas(area);
        let title = match dialog.page {
            Page::Window(_) => "Scheduling window",
            Page::Slots if dialog.draft.action == "move" => "Move block",
            Page::Slots => "Reserve time",
            Page::Preview if dialog.draft.action == "remove" => "Remove block?",
            Page::Preview if dialog.draft.action == "move" => "Preview move",
            Page::Preview => "Preview reservation",
        };
        let heading_text = format!(
            " {title}  ·  {}  ·  {}",
            clean(&task.context),
            clean(&task.title)
        );
        frame.render_widget(
            Paragraph::new(clip(&heading_text, heading.width.into())).style(self.bar()),
            heading,
        );
        if let Some(editor) = &dialog.editor
            && editor.field == Field::Names
        {
            editor.names(frame, content, plan, self.selection());
        } else {
            match dialog.page {
                Page::Window(field) => dialog.window(frame, content, plan, self.selection(), field),
                Page::Slots => dialog.slots(frame, content, task, plan, self.selection()),
                Page::Preview => frame.render_widget(
                    Paragraph::new(dialog.preview_rows(plan, task, content)),
                    content,
                ),
            }
        }
        frame.render_widget(Paragraph::new(clean(&self.notice)).fg(theme::ERROR), notice);
        frame.render_widget(Paragraph::new(format!(" {second}")), extra);
        frame.render_widget(
            Paragraph::new(theme::hints(first)).style(theme::strip()),
            hint,
        );
        if let Some(editor) = &dialog.editor {
            editor.draw(frame, input);
        }
    }
}
