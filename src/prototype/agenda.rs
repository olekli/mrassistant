//! The picker and the service use the same local-minute interval rules.
//! Inputs are the entire planning snapshot, never the filtered agenda.
use super::{Todo, planning::*};
use anyhow::{Context, Result, ensure};
use chrono::{Duration, NaiveDate, NaiveDateTime, Timelike};
use std::collections::BTreeMap;

#[cfg(feature = "prototype-server")]
mod fixtures;
#[cfg(feature = "prototype-server")]
mod storage;
#[cfg(test)]
mod tests;
#[cfg(feature = "prototype-server")]
pub(super) use fixtures::samples;
#[cfg(feature = "prototype-server")]
pub(super) use storage::{edit, list, scoped_edit};

#[cfg(feature = "prototype-server")]
pub(super) fn timezone() -> String {
    std::env::var("MRASSISTANT_PROTOTYPE_TZ").unwrap_or_else(|_| "Europe/Berlin".into())
}

const FORMAT: &str = "%Y-%m-%dT%H:%M";

fn minute(raw: &str) -> Option<NaiveDateTime> {
    if raw.len() != 16 {
        return None;
    }
    let value = NaiveDateTime::parse_from_str(raw, FORMAT).ok()?;
    (value.format(FORMAT).to_string() == raw).then_some(value)
}

fn bound(raw: &str, until: bool) -> Option<NaiveDateTime> {
    if raw.len() != 10 {
        return minute(raw);
    }
    let date = raw.parse::<NaiveDate>().ok()?;
    let date = if until { date.succ_opt()? } else { date };
    date.and_hms_opt(0, 0, 0)
}

/// Half-open intervals let a block end exactly when a meeting begins.
#[derive(Clone, Copy)]
struct Span {
    start: NaiveDateTime,
    end: NaiveDateTime,
}

impl Span {
    fn event(e: &Event) -> Option<Self> {
        let start = minute(&e.start)?;
        let end = minute(&e.end)?;
        (start < end).then_some(Self { start, end })
    }

    fn overlap(self, other: Self) -> Option<Self> {
        let start = self.start.max(other.start);
        let end = self.end.min(other.end);
        (start < end).then_some(Self { start, end })
    }

    fn contains(self, block: Self) -> bool {
        self.start <= block.start && block.end <= self.end
    }
}

fn busy(plan: &Planning, except: Option<&str>) -> Result<Vec<Span>> {
    ensure!(
        !plan.calendars.iter().any(|c| c.stale),
        "Availability incomplete. Refresh stale calendars before reserving time"
    );
    let mut spans = Vec::new();
    for event in &plan.events {
        if matches!(event.kind.as_str(), "window" | "free" | "cancelled")
            || (event.kind == "block" && Some(event.id.as_str()) == except)
        {
            continue;
        }
        let mut span = Span::event(event).context("Availability incomplete. Invalid event")?;
        let travel = Duration::minutes(event.travel.clamp(0, 1440));
        span.start -= travel;
        span.end += travel;
        spans.push(span);
    }
    spans.sort_by_key(|s| s.start);
    Ok(spans)
}

fn matches(window: &Window, event: &Event) -> bool {
    window
        .names
        .iter()
        .any(|n| n.eq_ignore_ascii_case(&event.title))
}

/// A date-only upper bound includes the entire local day. A planned work
/// date chooses the picker's starting week, never a hard lower bound.
fn limits(plan: &Planning, task: &Todo, manual: bool) -> Result<Span> {
    let window = plan.windows.get(&task.key);
    let mut start = minute(&plan.now).context("Missing calendar clock")?;
    let mut end = NaiveDateTime::MAX;
    if let Some(window) = window {
        if let Some(from) = &window.from {
            start = start.max(bound(from, false).context("Invalid earliest start")?);
        }
        if let Some(until) = &window.until {
            end = bound(until, true).context("Invalid latest finish")?;
        }
    }
    // A manually entered time on an unrestricted task may be explicitly
    // confirmed past the deadline. Never propose such a slot automatically.
    if (!manual || window.is_some())
        && let Some(deadline) = &task.deadline
    {
        end = end.min(bound(deadline, true).context("Invalid deadline")?);
    }
    Ok(Span { start, end })
}

pub(super) fn fits(
    plan: &Planning,
    task: &Todo,
    event: &Event,
    except: Option<&str>,
) -> Result<()> {
    ensure!(!task.completed, "Reopen the task before reserving time");
    ensure!(
        plan.calendars
            .iter()
            .any(|c| c.name == event.calendar && c.writable && c.contexts.contains(&task.context)),
        "Choose a writable calendar in this task's context"
    );
    let block = Span::event(event).context("Use a valid start and later end (YYYY-MM-DDTHH:MM)")?;
    ensure!(
        block.end - block.start <= Duration::days(1),
        "Use 1–1440 minutes"
    );
    ensure!(
        limits(plan, task, true)?.contains(block),
        "Outside the available time, task bounds or deadline"
    );
    if let Some(window) = plan.windows.get(&task.key)
        && window.mode != "once"
    {
        ensure!(
            plan.events
                .iter()
                .any(|candidate| candidate.kind == "window"
                    && (window.mode == "prefer" || matches(window, candidate))
                    && Span::event(candidate).is_some_and(|s| s.contains(block))),
            "The entire block must fit in an allowed window"
        );
    }
    ensure!(
        busy(plan, except)?
            .iter()
            .all(|s| s.overlap(block).is_none()),
        "Calendar conflict. Refresh and choose a different time"
    );
    Ok(())
}

/// Subtract appointments, including overlaps and travel, before suggesting
/// quarter-hour starts. Keep both exact edges of off-grid gaps as options.
fn gaps(mut span: Span, conflicts: &[Span], mut visit: impl FnMut(Span)) {
    for &busy in conflicts {
        if busy.start >= span.end {
            break;
        }
        if span.start < busy.start {
            visit(Span {
                start: span.start,
                end: busy.start,
            });
        }
        span.start = span.start.max(busy.end);
        if span.start >= span.end {
            return;
        }
    }
    visit(span);
}

pub(super) fn slots(
    plan: &Planning,
    task: &Todo,
    first_day: &str,
    minutes: i64,
    except: Option<&str>,
) -> Vec<Slot> {
    if task.completed || !(1..=1440).contains(&minutes) {
        return Vec::new();
    }
    let (Some(start), Ok(limits), Ok(busy)) = (
        bound(first_day, false),
        limits(plan, task, false),
        busy(plan, except),
    ) else {
        return Vec::new();
    };
    let Some(range) = limits.overlap(Span {
        start,
        end: start + Duration::days(7),
    }) else {
        return Vec::new();
    };
    let duration = Duration::minutes(minutes);
    let mut choices: BTreeMap<NaiveDateTime, Slot> = BTreeMap::new();
    let mut offer = |span: Span, label: &str, fallback: bool| {
        let Some(span) = span.overlap(range) else {
            return;
        };
        gaps(span, &busy, |free| {
            let last = free.end - duration;
            let mut cursor = free.start;
            while cursor <= last {
                if choices.get(&cursor).is_none_or(|s| s.fallback && !fallback) {
                    choices.insert(
                        cursor,
                        Slot {
                            start: cursor.format(FORMAT).to_string(),
                            end: (cursor + duration).format(FORMAT).to_string(),
                            label: label.to_owned(),
                            fallback,
                        },
                    );
                }
                if cursor == last {
                    break;
                }
                cursor = last.min(cursor + Duration::minutes(15 - i64::from(cursor.minute() % 15)));
            }
        });
    };
    match plan.windows.get(&task.key) {
        Some(w) if w.mode == "once" => offer(range, "One-off", false),
        Some(w) => {
            for event in plan.events.iter().filter(|e| e.kind == "window") {
                let fallback = !matches(w, event);
                if (!fallback || w.mode == "prefer")
                    && let Some(span) = Span::event(event)
                {
                    offer(span, &event.title, fallback);
                }
            }
        }
        None => {
            for day in 0..7 {
                let date = start + Duration::days(day);
                offer(
                    Span {
                        start: date + Duration::hours(8),
                        end: date + Duration::hours(19),
                    },
                    "Manual",
                    false,
                );
            }
        }
    }
    let mut results: Vec<_> = choices.into_values().collect();
    results.sort_by_key(|s| s.fallback);
    results
}
