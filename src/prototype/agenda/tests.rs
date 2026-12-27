use super::*;

const DAY: &str = "2026-03-27";

fn task() -> Todo {
    serde_json::from_value(serde_json::json!({
        "key":"PILOT-7", "title":"Book the room", "summary":"", "priority":3,
        "completed":false, "notes":[], "sync":"local only", "context":"pilot",
        "revision":1, "checklist":[]
    }))
    .unwrap()
}

fn event(kind: &str, title: &str, start: &str, end: &str) -> Event {
    Event {
        id: title.into(),
        title: title.into(),
        kind: kind.into(),
        calendar: "Work".into(),
        start: format!("{DAY}T{start}"),
        end: format!("{DAY}T{end}"),
        ..Default::default()
    }
}

fn plan() -> Planning {
    Planning {
        today: DAY.into(),
        now: format!("{DAY}T08:00"),
        calendars: vec![Calendar {
            name: "Work".into(),
            contexts: vec!["pilot".into()],
            writable: true,
            ..Default::default()
        }],
        windows: BTreeMap::from([(
            task().key,
            Window {
                mode: "only".into(),
                names: vec!["Calls".into()],
                minutes: 45,
                ..Default::default()
            },
        )]),
        ..Default::default()
    }
}

#[test]
fn calls_leave_one_slot_until_a_new_commitment_arrives() {
    let mut plan = plan();
    plan.events = vec![
        event("window", "Calls", "09:00", "12:00"),
        Event {
            travel: 15,
            calendar: "Personal".into(),
            ..event("busy", "Appointment", "09:30", "10:15")
        },
        event("blocked", "BLOCKED", "11:15", "12:00"),
        event("free", "Holiday", "09:00", "12:00"),
        event("cancelled", "Checkup", "09:00", "12:00"),
    ];
    let block = event("block", "Call", "10:30", "11:15");
    let result = slots(&plan, &task(), DAY, 45, None);
    assert_eq!(
        result,
        [Slot {
            start: block.start.clone(),
            end: block.end.clone(),
            label: "Calls".into(),
            fallback: false
        }]
    );
    fits(&plan, &task(), &block, None).unwrap();
    plan.events
        .push(event("busy", "Late meeting", "11:14", "11:30"));
    assert!(slots(&plan, &task(), DAY, 45, None).is_empty());
    assert!(
        fits(&plan, &task(), &block, None)
            .unwrap_err()
            .to_string()
            .contains("conflict")
    );
}

#[test]
fn only_requires_a_match_and_prefer_deduplicates_before_fallback() {
    let mut plan = plan();
    plan.events = vec![
        event("window", "Errands", "09:00", "09:45"),
        event("window", "Errands", "11:00", "11:45"),
        event("window", "Calls", "11:00", "11:45"),
    ];
    let alternative = event("block", "Fallback", "09:00", "09:45");
    assert!(fits(&plan, &task(), &alternative, None).is_err());
    assert_eq!(slots(&plan, &task(), DAY, 45, None).len(), 1);
    plan.windows.get_mut("PILOT-7").unwrap().mode = "prefer".into();
    let result = slots(&plan, &task(), DAY, 45, None);
    assert_eq!(result.len(), 2);
    assert_eq!(result[0].label, "Calls");
    assert!(!result[0].fallback && result[1].fallback);
    fits(&plan, &task(), &alternative, None).unwrap();
    let outside = event("block", "Outside", "12:00", "12:45");
    assert!(fits(&plan, &task(), &outside, None).is_err());
    plan.windows.get_mut("PILOT-7").unwrap().from = Some(format!("{DAY}T09:10"));
    assert!(fits(&plan, &task(), &alternative, None).is_err());
    assert_eq!(slots(&plan, &task(), DAY, 45, None).len(), 1);
    plan.events.push(event("busy", "Meeting", "11:00", "11:45"));
    assert!(slots(&plan, &task(), DAY, 45, None).is_empty());
}

#[test]
fn one_off_never_combines_short_gaps_and_keeps_exact_edges() {
    let mut plan = plan();
    plan.windows.insert(
        task().key,
        Window {
            mode: "once".into(),
            minutes: 45,
            from: Some(format!("{DAY}T09:07")),
            until: Some(format!("{DAY}T10:37")),
            names: vec![],
        },
    );
    plan.events.push(event("busy", "Sync", "09:37", "10:07"));
    assert!(slots(&plan, &task(), DAY, 45, None).is_empty());
    let edges = slots(&plan, &task(), DAY, 30, None);
    assert_eq!(edges.len(), 2);
    assert!(edges[0].start.ends_with("09:07"));
    assert!(edges[1].end.ends_with("10:37"));
    plan.now = format!("{DAY}T09:08");
    assert_eq!(slots(&plan, &task(), DAY, 30, None).len(), 1);
}

#[test]
fn deadline_includes_last_minute_but_manual_confirmation_may_go_later() {
    let mut task = task();
    task.deadline = Some(DAY.into());
    task.scheduled = Some("2026-03-30".into());
    let mut plan = plan();
    plan.windows.insert(
        task.key.clone(),
        Window {
            mode: "once".into(),
            minutes: 45,
            from: Some(format!("{DAY}T23:15")),
            until: Some("2026-03-30".into()),
            names: vec![],
        },
    );
    let result = slots(&plan, &task, DAY, 45, None);
    assert_eq!(result.len(), 1);
    assert_eq!(result[0].end, "2026-03-28T00:00");
    let mut block = event("block", "Evening", "23:15", "23:59");
    block.end = "2026-03-28T00:01".into();
    assert!(fits(&plan, &task, &block, None).is_err());
    plan.windows.clear();
    fits(&plan, &task, &block, None).unwrap();
    assert!(slots(&plan, &task, "2026-03-28", 45, None).is_empty());
}

#[test]
fn move_excludes_only_its_original_block_and_checks_context_and_staleness() {
    let mut plan = plan();
    plan.windows.clear();
    plan.events.push(event("block", "self", "09:00", "09:45"));
    plan.events.push(event("block", "other", "10:00", "10:45"));
    let mut candidate = event("block", "self", "09:15", "10:00");
    assert!(fits(&plan, &task(), &candidate, None).is_err());
    fits(&plan, &task(), &candidate, Some("self")).unwrap();
    candidate.end = format!("{DAY}T10:01");
    assert!(fits(&plan, &task(), &candidate, Some("self")).is_err());
    candidate.end = format!("{DAY}T10:00");
    candidate.calendar = "Elsewhere".into();
    assert!(fits(&plan, &task(), &candidate, Some("self")).is_err());
    candidate.calendar = "Work".into();
    plan.calendars[0].stale = true;
    assert!(fits(&plan, &task(), &candidate, Some("self")).is_err());
    assert!(slots(&plan, &task(), DAY, 45, Some("self")).is_empty());
}

#[cfg(feature = "prototype-server")]
#[test]
fn shared_series_moves_once_and_repeats_at_local_hour_across_summer_time() {
    let mut plan = plan();
    fixtures::recurrences(&mut plan, DAY.parse().unwrap()).unwrap();
    let series: Vec<_> = plan
        .events
        .iter()
        .filter(|e| e.calendar == "Shared")
        .take(3)
        .map(|e| e.start.as_str())
        .collect();
    assert_eq!(
        series,
        ["2026-03-27T13:15", "2026-04-03T14:15", "2026-04-17T13:15"]
    );
    for day in [DAY, "2026-03-30"] {
        let result = slots(&plan, &task(), day, 45, None);
        assert_eq!(result[0].start, format!("{day}T09:00"));
    }
}
