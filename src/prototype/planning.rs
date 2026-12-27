//! Shared local calendar and task planning data. Times are local to the
//! display timezone, ISO dates or minute-precision YYYY-MM-DDTHH:MM.
use super::*;

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(default)]
pub(super) struct Planning {
    pub today: String,
    pub now: String,
    pub timezone: String,
    pub calendars: Vec<Calendar>,
    pub events: Vec<Event>,
    pub windows: std::collections::BTreeMap<String, Window>, // task key
    pub briefing: Vec<Brief>,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(default)]
pub(super) struct Calendar {
    pub name: String,
    pub contexts: Vec<String>,
    pub writable: bool,
    pub stale: bool,
    pub last_success: String,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(default)]
pub(super) struct Event {
    pub id: String,
    pub title: String,
    pub calendar: String,
    pub start: String,
    pub end: String,
    pub location: String,
    pub kind: String, // busy, free, window, blocked, block
    pub task: Option<String>,
    pub travel: i64,
    pub all_day: bool,
    pub recurring: bool,
    pub revision: i64,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub(super) struct Window {
    pub mode: String, // only, prefer, once
    pub names: Vec<String>,
    pub from: Option<String>,
    pub until: Option<String>,
    pub minutes: i64,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(default)]
pub(super) struct Brief {
    pub key: String,
    pub group: String, // Overdue, Today, Due soon, Priority, Other open work
    pub reason: String,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(default)]
pub(super) struct PlanEdit {
    pub request_id: Uuid,
    pub key: String,
    pub revision: i64,  // expected task revision
    pub action: String, // window, clear, block, move, remove
    pub window: Option<Window>,
    pub event: Option<Event>, // block, move, remove (id + revision for existing)
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(super) struct Slot {
    pub start: String,
    pub end: String,
    pub label: String,
    pub fallback: bool,
}
pub(super) fn scheduled_day(task: &Todo) -> Option<&str> {
    let day = task.scheduled.as_deref()?.get(..10)?;
    day.parse::<chrono::NaiveDate>().ok().map(|_| day)
}

#[cfg(any(feature = "prototype-server", test))]
impl Planning {
    pub(super) fn rank(&mut self, tasks: &[Todo]) -> Result<()> {
        let today = self.today.parse::<chrono::NaiveDate>()?;
        let soon = (today + chrono::Days::new(2)).to_string();
        let start = format!("{today}T00:00");
        let end = format!("{}T00:00", today + chrono::Days::new(1));
        let blocks: std::collections::BTreeSet<_> = self
            .events
            .iter()
            .filter(|e| e.kind == "block" && e.start < end && e.end > start)
            .filter_map(|e| e.task.as_deref())
            .collect();
        let mut rows = vec![];
        for task in tasks.iter().filter(|t| !t.completed) {
            let planned = scheduled_day(task);
            let due = task.deadline.as_deref();
            let today = self.today.as_str();
            let (band, reason) = match due {
                Some(day) if day < today => (0, format!("Due {day}")),
                Some(day) if day == today => (1, "Due today".into()),
                _ if blocks.contains(task.key.as_str()) => (1, "Reserved today".into()),
                _ if planned == Some(today) => (1, "Planned today".into()),
                _ if planned.is_some_and(|p| p < today) => {
                    (1, format!("Planned {}", planned.unwrap()))
                }
                Some(day) if day <= soon.as_str() => (2, format!("Due {day}")),
                _ if task.priority <= 2 && planned.is_none() => {
                    (3, format!("P{} priority", task.priority))
                }
                _ => (
                    4,
                    planned
                        .map(|p| format!("Planned {p}"))
                        .unwrap_or_else(|| "Open".into()),
                ),
            };
            let group = [
                "Overdue",
                "Today",
                "Due soon",
                "Priority",
                "Other open work",
            ][band];
            let sort = (
                band,
                due.unwrap_or("~"),
                task.priority,
                task.scheduled.as_deref().unwrap_or("~"),
                &task.context,
                &task.key,
            );
            rows.push((
                sort,
                Brief {
                    key: task.key.clone(),
                    group: group.into(),
                    reason,
                },
            ));
        }
        rows.sort_unstable_by(|a, b| a.0.cmp(&b.0));
        self.briefing = rows.into_iter().map(|(_, b)| b).collect();
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn task(key: &str, p: i16, due: Option<&str>, planned: Option<&str>) -> Todo {
        serde_json::from_value(
            json!({"key":key,"title":"Same title","priority":p,"summary":"",
            "deadline":due,"scheduled":planned,"completed":false,"notes":[],"sync":"local only",
            "context":"studio","revision":1,"checklist":[]}),
        )
        .unwrap()
    }
    #[test]
    fn one_row_per_open_task_across_groups_and_midnight() {
        let mut tasks = vec![
            task("priority", 2, None, None),
            task(
                "planned",
                1,
                None,
                Some("2026-03-30T12:15:00 Europe/Berlin"),
            ),
            task("no date", 3, None, None),
            task("soon", 4, Some("2026-03-30"), Some("2026-04-04")),
            task("missed", 3, None, Some("2026-03-27")),
            task("late", 1, Some("2026-03-27"), Some("2026-03-28")),
            task("booking", 4, None, None),
            task("completed", 1, Some("2026-03-01"), None),
        ];
        tasks[7].completed = true;
        tasks[3].parent = Some("no date".into());
        let mut plan = Planning {
            today: "2026-03-28".into(),
            events: vec![
                Event {
                    kind: "block".into(),
                    task: Some("booking".into()),
                    start: "2026-03-27T23:15".into(),
                    end: "2026-03-28T00:30".into(),
                    ..Default::default()
                },
                Event {
                    kind: "block".into(),
                    task: Some("booking".into()),
                    start: "2026-03-28T23:15".into(),
                    end: "2026-03-29T00:00".into(),
                    ..Default::default()
                },
            ],
            ..Default::default()
        };
        plan.rank(&tasks).unwrap();
        assert_eq!(
            plan.briefing
                .iter()
                .map(|b| (b.key.as_str(), b.group.as_str()))
                .collect::<Vec<_>>(),
            [
                ("late", "Overdue"),
                ("missed", "Today"),
                ("booking", "Today"),
                ("soon", "Due soon"),
                ("priority", "Priority"),
                ("planned", "Other open work"),
                ("no date", "Other open work")
            ]
        );
        plan.today = "2026-03-30".into();
        plan.rank(&tasks).unwrap();
        assert_eq!(
            plan.briefing
                .iter()
                .find(|b| b.key == "planned")
                .unwrap()
                .group,
            "Today"
        );
        assert_eq!(
            plan.briefing
                .iter()
                .find(|b| b.key == "booking")
                .unwrap()
                .group,
            "Other open work"
        );
    }
}
