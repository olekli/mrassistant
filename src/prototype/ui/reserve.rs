//! Local drafts for task windows and calendar blocks. Editing, browsing weeks
//! and previewing never send a command. Only a confirmed draft may be sent.
use super::super::{
    agenda,
    planning::{Event, PlanEdit, Planning, Slot, Window, scheduled_day},
};
use super::*;
use anyhow::{Context, bail};
use chrono::{NaiveDate, NaiveDateTime, TimeDelta};

mod render;
#[cfg(test)]
mod tests;

const MODES: [(&str, &str); 4] = [
    ("only", "Only"),
    ("prefer", "Prefer"),
    ("once", "One-off"),
    ("", "No window"),
];

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Field {
    Mode,
    Names,
    From,
    Until,
    Minutes,
    Save,
    Title,
    Start,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Page {
    Window(Field),
    Slots,
    Preview,
}

#[derive(PartialEq, Eq, Debug)]
enum Step {
    Stay,
    Cancel,
    Submit,
}

pub(super) struct Dialog {
    draft: PlanEdit,
    page: Page,
    first: NaiveDate,
    slots: Vec<Slot>,
    index: usize,
    minutes: i64,
    show_windows: bool,
    editor: Option<Editor>,
    submitted: bool,
}

struct Editor {
    field: Field,
    text: String,
    cursor: usize,
    replace: bool,
    selected: Vec<String>,
    index: usize,
}

fn duration(text: &str) -> Result<i64> {
    text.trim()
        .parse::<i64>()
        .ok()
        .filter(|n| (1..=1440).contains(n))
        .context("Enter a duration from 1 to 1440 minutes")
}

fn minute(text: &str) -> Result<NaiveDateTime> {
    NaiveDateTime::parse_from_str(text, "%Y-%m-%dT%H:%M")
        .context("Use YYYY-MM-DD HH:MM for the start time")
}

fn iso(time: NaiveDateTime) -> String {
    time.format("%Y-%m-%dT%H:%M").to_string()
}

fn date(text: &str) -> Result<NaiveDate> {
    text.get(..10)
        .and_then(|d| d.parse().ok())
        .context("Expected a date in YYYY-MM-DD format")
}

fn input_time(text: &str, day: NaiveDate, bound: bool) -> Result<Option<String>> {
    let text = text.trim();
    if bound && text.is_empty() {
        return Ok(None);
    }
    if bound && let Ok(d) = text.parse::<NaiveDate>() {
        return Ok(Some(d.to_string()));
    }
    let text = if !text.contains('-') {
        format!("{day}T{text}")
    } else {
        text.replace(' ', "T")
    };
    Ok(Some(iso(minute(&text)?)))
}

fn mode_name(mode: &str) -> &'static str {
    MODES
        .iter()
        .find(|(k, _)| *k == mode)
        .map_or("No window", |(_, label)| label)
}

fn fields(mode: &str) -> &'static [Field] {
    use Field::*;
    match mode {
        "" => &[Mode, Save],
        "once" => &[Mode, From, Until, Minutes, Save],
        _ => &[Mode, Names, From, Until, Minutes, Save],
    }
}

fn destinations<'a>(plan: &'a Planning, task: &Todo) -> Vec<&'a str> {
    plan.calendars
        .iter()
        .filter(|c| c.writable && c.contexts.contains(&task.context))
        .map(|c| c.name.as_str())
        .collect()
}

impl Editor {
    fn choices<'p>(&self, plan: &'p Planning) -> Vec<&'p str> {
        let query = self.text.to_lowercase();
        let mut names: Vec<_> = plan
            .events
            .iter()
            .filter(|event| event.kind == "window")
            .map(|event| event.title.as_str())
            .filter(|name| name.to_lowercase().contains(&query))
            .collect();
        names.sort_unstable();
        names.dedup();
        names
    }

    fn insert(&mut self, value: &str) {
        if self.replace {
            self.clear();
        }
        if self.text.len() + value.len() <= 8192 {
            self.text.insert_str(self.cursor, value);
            self.cursor += value.len();
            self.index = 0;
        }
    }

    fn clear(&mut self) {
        self.text.clear();
        self.replace = false;
        self.cursor = 0;
        self.index = 0;
    }

    fn key(&mut self, key: KeyEvent, plan: &Planning) -> Result<()> {
        if self.field == Field::Names {
            let names = self.choices(plan);
            match key.code {
                Key::Down => self.index = (self.index + 1).min(names.len().saturating_sub(1)),
                Key::Up => self.index = self.index.saturating_sub(1),
                Key::Tab => {
                    let name = *names.get(self.index).context("No matching window")?;
                    if let Some(i) = self.selected.iter().position(|v| v == name) {
                        self.selected.remove(i);
                    } else {
                        self.selected.push(name.to_owned());
                    }
                    self.clear();
                }
                _ => return self.type_key(key),
            }
            return Ok(());
        }
        self.type_key(key)
    }

    fn type_key(&mut self, key: KeyEvent) -> Result<()> {
        let ctrl = key.modifiers.contains(KeyModifiers::CONTROL);
        let last = self.text[..self.cursor]
            .grapheme_indices(true)
            .next_back()
            .map_or(0, |(i, _)| i);
        let next = self.cursor
            + self.text[self.cursor..]
                .graphemes(true)
                .next()
                .map_or(0, str::len);
        match key.code {
            Key::Char('u') if ctrl => self.clear(),
            Key::Char(ch) if !ctrl && !ch.is_control() => self.insert(&ch.to_string()),
            Key::Home => self.cursor = 0,
            Key::End => self.cursor = self.text.len(),
            Key::Left => self.cursor = last,
            Key::Right => self.cursor = next,
            Key::Delete | Key::Backspace if self.replace => self.clear(),
            Key::Delete => self.text.replace_range(self.cursor..next, ""),
            Key::Backspace => {
                self.text.replace_range(last..self.cursor, "");
                self.cursor = last;
            }
            _ => return Ok(()),
        }
        if matches!(key.code, Key::Delete | Key::Backspace) {
            self.index = 0;
        }
        self.replace = false;
        Ok(())
    }
}

impl Dialog {
    fn open(
        plan: &Planning,
        task: &Todo,
        verb: &str,
        arg: &str,
        linked: Option<&Event>,
    ) -> Result<Self> {
        let today = date(&plan.today)?;
        let saved = plan.windows.get(&task.key);
        let minutes = saved.map_or(45, |w| w.minutes);
        let mut first = scheduled_day(task)
            .and_then(|s| date(s).ok())
            .unwrap_or(today)
            .max(today);
        // Show a usable week when a planned date is after the deadline
        // or a future one-off window is beyond the first seven days.
        let latest = saved
            .and_then(|w| w.until.as_deref())
            .into_iter()
            .chain(task.deadline.as_deref())
            .filter_map(|s| date(s).ok())
            .min();
        if latest.is_some_and(|end| end < first) {
            first = today;
        }
        if let Some(start) = saved
            .and_then(|w| w.from.as_deref())
            .and_then(|s| date(s).ok())
        {
            first = first.max(start);
        }
        let mut dialog = Self {
            draft: PlanEdit {
                request_id: Uuid::new_v4(),
                key: task.key.clone(),
                revision: task.revision,
                action: verb.trim_end_matches("-block").into(),
                ..Default::default()
            },
            page: Page::Slots,
            first,
            minutes,
            slots: vec![],
            index: 0,
            show_windows: false,
            editor: None,
            submitted: false,
        };
        match verb {
            "window" => {
                ensure!(matches!(arg, "" | "clear"), "Use :window or :window clear");
                let mut window = saved.cloned().unwrap_or_else(|| Window {
                    mode: "only".into(),
                    minutes,
                    ..Default::default()
                });
                dialog.page = if arg == "clear" {
                    window.mode.clear();
                    Page::Window(Field::Save)
                } else {
                    Page::Window(Field::Mode)
                };
                dialog.draft.window = Some(window);
                return Ok(dialog);
            }
            "block" => {
                ensure!(!task.completed, "Reopen the task before reserving time");
                if !arg.is_empty() {
                    dialog.minutes = duration(arg)?;
                }
                let calendar = destinations(plan, task)
                    .first()
                    .copied()
                    .context("No writable calendar for this task")?
                    .to_owned();
                dialog.draft.event = Some(Event {
                    title: clean(&task.title),
                    calendar,
                    task: Some(task.key.clone()),
                    kind: "block".into(),
                    ..Default::default()
                });
            }
            "move-block" | "remove-block" => {
                ensure!(arg.is_empty(), "Use :{verb} without an argument");
                let event = linked
                    .filter(|e| e.kind == "block" && e.task.as_ref() == Some(&task.key))
                    .context("Select a linked calendar block")?;
                dialog.draft.event = Some(event.clone());
                dialog.minutes = (minute(&event.end)? - minute(&event.start)?).num_minutes();
                if verb == "remove-block" {
                    dialog.page = Page::Preview;
                    return Ok(dialog);
                }
                dialog.first = date(&event.start)?.max(today);
            }
            _ => bail!("Unknown calendar action"),
        }
        dialog.load(plan, task);
        if verb == "move-block"
            && let Some(event) = linked
        {
            dialog.index = dialog
                .slots
                .iter()
                .position(|s| s.start == event.start)
                .unwrap_or_default();
        }
        Ok(dialog)
    }

    pub(super) fn paste(&mut self, text: &str) {
        if let Some(editor) = &mut self.editor {
            editor.insert(&clean(text));
        }
    }

    fn except(&self) -> Option<&str> {
        self.draft
            .event
            .as_ref()
            .map(|e| e.id.as_str())
            .filter(|s| !s.is_empty())
    }

    fn load(&mut self, plan: &Planning, task: &Todo) {
        self.slots = agenda::slots(
            plan,
            task,
            &self.first.to_string(),
            self.minutes,
            self.except(),
        );
        self.index = 0;
        self.page = Page::Slots;
    }

    fn reload(&mut self, state: &Snapshot) -> bool {
        let Some(task) = state
            .todos
            .iter()
            .find(|t| t.key == self.draft.key && t.revision == self.draft.revision)
        else {
            return false;
        };
        if let Some(event) = &self.draft.event {
            if self.draft.action == "remove"
                || (!event.id.is_empty()
                    && !state
                        .planning
                        .events
                        .iter()
                        .any(|e| e.id == event.id && e.revision == event.revision))
            {
                return false;
            }
            self.load(&state.planning, task);
        }
        self.draft.request_id = Uuid::new_v4();
        true
    }

    fn validate_preview(&self, plan: &Planning, task: &Todo) -> Result<()> {
        let event = self.draft.event.as_ref().unwrap();
        ensure!(
            (1..=350).contains(&event.title.trim().chars().count()),
            "Press t to enter a title of 1–350 characters"
        );
        agenda::fits(plan, task, event, self.except())
    }

    fn manual_start(&self) -> String {
        if self.page == Page::Preview {
            self.draft.event.as_ref().unwrap().start.clone()
        } else {
            self.slots
                .get(self.index)
                .map(|s| s.start.clone())
                .unwrap_or_else(|| format!("{}T09:00", self.first))
        }
    }

    fn edit(&mut self, field: Field) {
        let window = self.draft.window.as_ref();
        let value = match field {
            Field::Title => self.draft.event.as_ref().unwrap().title.clone(),
            Field::Minutes => self.minutes.to_string(),
            Field::Start => self.manual_start().replace('T', " "),
            Field::From | Field::Until => {
                let w = window.unwrap();
                let bound = if field == Field::From {
                    &w.from
                } else {
                    &w.until
                };
                bound.as_deref().unwrap_or_default().replace('T', " ")
            }
            _ => String::new(),
        };
        if let Page::Window(_) = self.page {
            self.page = Page::Window(field);
        }
        self.editor = Some(Editor {
            field,
            cursor: value.len(),
            replace: !value.is_empty(),
            text: value,
            selected: window.map(|w| w.names.clone()).unwrap_or_default(),
            index: 0,
        });
    }

    fn apply_edit(&mut self, plan: &Planning, task: &Todo) -> Result<()> {
        let editor = self.editor.as_ref().unwrap();
        let text = editor.text.trim();
        match editor.field {
            Field::Names => {
                let mut names = editor.selected.clone();
                if !text.is_empty() || names.is_empty() {
                    let name = *editor
                        .choices(plan)
                        .get(editor.index)
                        .context("No matching window")?;
                    if !names.iter().any(|n| n == name) {
                        names.push(name.into());
                    }
                }
                self.draft.window.as_mut().unwrap().names = names;
            }
            Field::Title => {
                ensure!(
                    (1..=350).contains(&text.chars().count()),
                    "Use a title of 1–350 characters"
                );
                self.draft.event.as_mut().unwrap().title = text.to_owned();
            }
            Field::From | Field::Until => {
                let window = self.draft.window.as_mut().unwrap();
                if editor.field == Field::From {
                    window.from = input_time(text, self.first, true)?;
                } else {
                    let day = window
                        .from
                        .as_deref()
                        .and_then(|s| date(s).ok())
                        .unwrap_or(self.first);
                    window.until = input_time(text, day, true)?;
                }
            }
            Field::Minutes => {
                self.minutes = duration(text)?;
                if let Some(w) = &mut self.draft.window {
                    w.minutes = self.minutes;
                } else {
                    let start = self.manual_start();
                    let preview = self.page == Page::Preview;
                    self.load(plan, task);
                    self.index = self
                        .slots
                        .iter()
                        .position(|s| s.start == start)
                        .unwrap_or_default();
                    if preview {
                        self.preview(start)?;
                    }
                }
            }
            Field::Start => {
                let day = date(&self.manual_start())?;
                self.preview(input_time(text, day, false)?.context("Enter a start time")?)?;
            }
            _ => unreachable!(),
        }
        self.editor = None;
        Ok(())
    }

    fn preview(&mut self, start: String) -> Result<()> {
        let end = minute(&start)?
            .checked_add_signed(TimeDelta::minutes(self.minutes))
            .context("Time is out of range")?;
        let event = self.draft.event.as_mut().unwrap();
        event.start = start;
        event.end = iso(end);
        self.page = Page::Preview;
        Ok(())
    }

    fn window_key(&mut self, field: Field, key: Key) -> Result<Step> {
        use Field::*;
        let window = self.draft.window.as_mut().unwrap();
        let rows = fields(&window.mode);
        let at = rows.iter().position(|f| *f == field).unwrap_or_default();
        let key = match (key, field) {
            (Key::Enter, Mode) => Key::Right,
            (Key::Enter, Save) => Key::Char('s'),
            _ => key,
        };
        match key {
            Key::Left | Key::Right | Key::Char('h' | 'l') => {
                let mode = MODES
                    .iter()
                    .position(|(id, _)| *id == window.mode)
                    .unwrap_or_default();
                let delta = if matches!(key, Key::Left | Key::Char('h')) {
                    MODES.len() - 1
                } else {
                    1
                };
                window.mode = MODES[(mode + delta) % MODES.len()].0.to_owned();
                self.page = Page::Window(Mode);
            }
            Key::Down | Key::Tab | Key::Char('j') => {
                self.page = Page::Window(rows[(at + 1) % rows.len()])
            }
            Key::Up | Key::BackTab | Key::Char('k') => {
                self.page = Page::Window(rows[(at + rows.len() - 1) % rows.len()])
            }
            Key::Char('s') => {
                if window.mode.is_empty() {
                    self.draft.action = "clear".into();
                } else if window.mode == "once" {
                    ensure!(
                        window.from.is_some() && window.until.is_some(),
                        "Set both bounds for a one-off interval"
                    );
                    window.names.clear();
                } else {
                    ensure!(
                        !window.names.is_empty(),
                        "Press n to choose one or more windows"
                    );
                }
                return Ok(Step::Submit);
            }
            Key::Enter => self.edit(field),
            Key::Char('n' | '/') if rows.contains(&Names) => self.edit(Names),
            Key::Char('f') if rows.contains(&From) => self.edit(From),
            Key::Char('u') if rows.contains(&Until) => self.edit(Until),
            Key::Char('d') if rows.contains(&Minutes) => self.edit(Minutes),
            _ => {}
        }
        Ok(Step::Stay)
    }

    fn key(&mut self, plan: &Planning, task: &Todo, key: KeyEvent) -> Result<Step> {
        if self.submitted {
            return Ok(match key.code {
                Key::Enter => Step::Submit,
                Key::Esc => Step::Cancel,
                _ => Step::Stay,
            });
        }
        if let Some(editor) = &mut self.editor {
            match key.code {
                Key::Esc => self.editor = None,
                Key::Enter => self.apply_edit(plan, task)?,
                _ => editor.key(key, plan)?,
            }
            return Ok(Step::Stay);
        }
        let remove = self.draft.action == "remove";
        if key.code == Key::Esc {
            if self.page == Page::Preview && !remove {
                self.page = Page::Slots;
                return Ok(Step::Stay);
            }
            return Ok(Step::Cancel);
        }
        if let Page::Window(field) = self.page {
            return self.window_key(field, key.code);
        }
        if remove {
            return Ok(if key.code == Key::Enter {
                Step::Submit
            } else {
                Step::Stay
            });
        }
        match key.code {
            Key::Char('d') => self.edit(Field::Minutes),
            Key::Char('m') => self.edit(Field::Start),
            Key::Char('t') => self.edit(Field::Title),
            Key::Char('c') | Key::Tab => {
                let choices = destinations(plan, task);
                ensure!(!choices.is_empty(), "No writable calendar for this task");
                let event = self.draft.event.as_mut().unwrap();
                let index = choices
                    .iter()
                    .position(|c| *c == event.calendar)
                    .map_or(0, |i| i + 1);
                event.calendar = choices[index % choices.len()].to_owned();
            }
            Key::Enter if self.page == Page::Preview => {
                self.validate_preview(plan, task)?;
                return Ok(Step::Submit);
            }
            Key::Char('+' | '-' | ']' | '[') => {
                let step = if matches!(key.code, Key::Char('+' | ']')) {
                    7
                } else {
                    -7
                };
                self.first = self
                    .first
                    .checked_add_signed(TimeDelta::days(step))
                    .context("Week is out of range")?;
                self.load(plan, task);
            }
            _ if self.page == Page::Preview => {}
            Key::Char('a') => self.show_windows = !self.show_windows,
            Key::Enter => {
                let slot = self
                    .slots
                    .get(self.index)
                    .context("Choose another week or duration")?;
                self.preview(slot.start.clone())?;
            }
            _ => {
                let n = self.slots.len().saturating_sub(1);
                self.index = match key.code {
                    Key::Down | Key::Char('j') => (self.index + 1).min(n),
                    Key::Up | Key::Char('k') => self.index.saturating_sub(1),
                    Key::PageDown => (self.index + 8).min(n),
                    Key::PageUp => self.index.saturating_sub(8),
                    Key::Home => 0,
                    Key::End => n,
                    _ => self.index,
                };
            }
        }
        Ok(Step::Stay)
    }
}

impl App {
    pub(super) fn begin_reserve(&mut self, verb: &str, arg: &str) -> Result<()> {
        ensure!(!self.disconnected, "Reconnect before editing");
        let task = self.planning_task().context("Select a task first")?;
        self.reserve = Some(Dialog::open(
            &self.state.planning,
            task,
            verb,
            arg.trim(),
            self.overview_event(),
        )?);
        self.input = None;
        Ok(())
    }

    pub(super) fn reserve_key(&mut self, dir: &Path, key: KeyEvent) -> Result<()> {
        let dialog = self.reserve.as_mut().unwrap();
        let task = self
            .state
            .todos
            .iter()
            .find(|t| t.key == dialog.draft.key)
            .context("Task is no longer available")?;
        match dialog.key(&self.state.planning, task, key)? {
            Step::Stay => return Ok(()),
            Step::Cancel => {
                let retry = dialog.submitted;
                self.reserve = None;
                if retry {
                    self.refresh(dir);
                }
                return Ok(());
            }
            Step::Submit => {}
        }
        let mut edit = dialog.draft.clone();
        if edit.action == "clear" {
            edit.window = None;
        }
        let action = edit.action.clone();
        let receipt = match call(dir, Request::Planning(Box::new(edit))) {
            Ok(value) => value,
            Err(error) => {
                // Retry a lost receipt unchanged. On a confirmed conflict refresh
                // all calendars and offer alternatives, never confirm on retry.
                if error.is::<io::Error>()
                    || error.is::<serde_json::Error>()
                    || error.to_string().contains("prototype frame")
                {
                    dialog.submitted = true;
                } else {
                    self.refresh(dir);
                    if self.disconnected || !self.reserve.as_mut().unwrap().reload(&self.state) {
                        self.reserve = None;
                    }
                }
                return Err(error);
            }
        };
        self.reserve = None;
        self.refresh(dir);
        if self.mode == Mode::Calendar
            && action != "remove"
            && let Some(id) = receipt["event"]["id"].as_str()
        {
            self.overview_select_event(id);
        }
        self.notice = match action.as_str() {
            "clear" => "Scheduling window cleared",
            "window" => "Scheduling window saved",
            "move" => "Calendar block moved",
            "remove" => "Calendar block removed",
            _ => "Time reserved",
        }
        .into();
        Ok(())
    }
}
