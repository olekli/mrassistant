use super::super::super::planning::Calendar;
use super::*;

fn reader() -> App {
    let mut app = display_tests::reader();
    app.mode = Mode::Task;
    app.task = "PILOT-1".into();
    let calendar = |name: &str, context: &str| Calendar {
        name: name.into(),
        contexts: vec![context.into()],
        writable: name != "Availability",
        ..Default::default()
    };
    let event = |name: &str, kind: &str, start: &str, end: &str| Event {
        id: name.into(),
        title: name.into(),
        kind: kind.into(),
        start: format!("2026-12-18T{start}"),
        end: format!("2026-12-18T{end}"),
        ..Default::default()
    };
    app.state.planning = Planning {
        today: "2026-12-17".into(),
        now: "2026-12-17T17:00".into(),
        timezone: "Europe/Berlin".into(),
        calendars: vec![
            calendar("Studio", "studio"),
            calendar("Work", "pilot"),
            calendar("Availability", "pilot"),
            calendar("Shared", "pilot"),
        ],
        events: vec![
            event("Calls", "window", "09:00", "12:00"),
            Event {
                travel: 15,
                ..event("Meeting", "busy", "09:30", "10:15")
            },
            event("BLOCKED", "blocked", "11:15", "12:00"),
            event("Errands", "window", "16:00", "18:00"),
        ],
        ..Default::default()
    };
    app
}

fn press(app: &mut App, key: Key) -> Result<Step> {
    app.reserve.as_mut().unwrap().key(
        &app.state.planning,
        &app.state.todos[0],
        KeyEvent::new(key, KeyModifiers::NONE),
    )
}

fn keys(app: &mut App, keys: &str) {
    for ch in keys.chars() {
        let key = match ch {
            '\n' => Key::Enter,
            '\t' => Key::Tab,
            '\x1b' => Key::Esc,
            _ => Key::Char(ch),
        };
        assert_eq!(press(app, key).unwrap(), Step::Stay);
    }
}

fn screen(app: &App, width: u16, height: u16) -> String {
    let buffer = display_tests::render_size(app, width, height);
    buffer
        .content
        .chunks(width.into())
        .map(|row| {
            row.iter()
                .map(|c| c.symbol())
                .collect::<String>()
                .trim_end()
                .to_owned()
        })
        .collect::<Vec<_>>()
        .join("\n")
}

#[test]
fn distant_one_off_starts_in_its_own_week_even_when_planned_later() {
    let mut app = reader();
    app.state.planning.windows.insert(
        app.task.clone(),
        Window {
            mode: "once".into(),
            from: Some("2027-01-18T14:30".into()),
            until: Some("2027-01-18T15:15".into()),
            minutes: 45,
            ..Default::default()
        },
    );
    app.state.todos[0].deadline = None;
    for day in [None, Some("2027-02-01".to_string())] {
        app.state.todos[0].scheduled = day;
        app.begin_reserve("block", "").unwrap();
        let dialog = app.reserve.as_ref().unwrap();
        assert_eq!(dialog.slots.len(), 1);
        assert_eq!(dialog.slots[0].start, "2027-01-18T14:30");
        app.reserve = None;
    }
}

#[test]
fn window_names_complete_toggle_and_cancel_without_changing_the_task() {
    let mut app = reader();
    app.begin_reserve("window", "").unwrap();
    assert!(press(&mut app, Key::Char('s')).is_err());
    keys(&mut app, "lnca\ter");
    let view = screen(&app, 80, 18);
    assert!(
        view.contains("Selected   Calls") && view.contains("Errands"),
        "{view}"
    );
    keys(&mut app, "\nnca\t\x1bf2026-12-18 10:00\nu17:00\nd30\n");
    assert_eq!(press(&mut app, Key::Char('s')).unwrap(), Step::Submit);
    let dialog = app.reserve.as_ref().unwrap();
    assert_eq!(
        dialog.draft.window.as_ref().unwrap(),
        &Window {
            mode: "prefer".into(),
            minutes: 30,
            names: vec!["Calls".into(), "Errands".into()],
            from: Some("2026-12-18T10:00".into()),
            until: Some("2026-12-18T17:00".into()),
        }
    );
    assert!(dialog.draft.event.is_none() && app.state.planning.windows.is_empty());
    assert_eq!(app.state.todos[0].deadline.as_deref(), Some("2026-12-21"));
}

#[test]
fn one_off_requires_bounds_and_clear_is_explicit() {
    let mut app = reader();
    app.begin_reserve("window", "").unwrap();
    keys(&mut app, "llf14:00\n");
    assert!(press(&mut app, Key::Char('s')).is_err());
    keys(&mut app, "u17:00\n");
    assert_eq!(press(&mut app, Key::Char('s')).unwrap(), Step::Submit);
    let draft = &app.reserve.as_ref().unwrap().draft;
    let w = draft.window.as_ref().unwrap();
    assert_eq!(w.mode, "once");
    assert_eq!(w.from.as_deref(), Some("2026-12-18T14:00"));
    app.state
        .planning
        .windows
        .insert(draft.key.clone(), w.clone());
    app.begin_reserve("window", "clear").unwrap();
    assert_eq!(press(&mut app, Key::Enter).unwrap(), Step::Submit);
    assert_eq!(app.reserve.as_ref().unwrap().draft.action, "clear");
}

#[test]
fn preview_changes_title_and_calendar_and_rechecks_conflicts() {
    let mut app = reader();
    app.state.planning.windows.insert(
        app.task.clone(),
        Window {
            mode: "prefer".into(),
            minutes: 45,
            names: vec!["Calls".into()],
            ..Default::default()
        },
    );
    app.begin_reserve("block", "").unwrap();
    let screen = screen(&app, 112, 20);
    for expected in ["10:30–11:15", "Alternative", "Meeting", "Calls"] {
        assert!(screen.contains(expected), "{screen}");
    }
    keys(&mut app, "+-\nct");
    app.reserve.as_mut().unwrap().paste("Call\nMira");
    keys(&mut app, "\n");
    let d = app.reserve.as_ref().unwrap();
    let e = d.draft.event.as_ref().unwrap().clone();
    assert_eq!(e.title, "Call Mira");
    assert_eq!(e.start, "2026-12-18T10:30");
    assert_eq!(e.calendar, "Shared");
    assert_eq!(press(&mut app, Key::Enter).unwrap(), Step::Submit);
    app.state.planning.events.push(e);
    assert!(press(&mut app, Key::Enter).is_err());
    keys(&mut app, "\x1b");
    assert_eq!(press(&mut app, Key::Esc).unwrap(), Step::Cancel);
}

#[test]
fn manual_and_small_terminal_preview_show_deadline_and_retry_stays_pinned() {
    let mut app = reader();
    app.begin_reserve("block", "60").unwrap();
    keys(&mut app, "jd30\nm2026-12-22 07:30\n");
    let view = screen(&app, 54, 10);
    for expected in ["After deadline", "07:30–08:00", "Work", "Enter confirm"] {
        assert!(view.contains(expected), "{view}");
    }
    assert_eq!(press(&mut app, Key::Enter).unwrap(), Step::Submit);
    let d = app.reserve.as_mut().unwrap();
    d.submitted = true;
    let edit = serde_json::to_string(&d.draft).unwrap();
    keys(&mut app, "mtd+c");
    assert_eq!(press(&mut app, Key::Enter).unwrap(), Step::Submit);
    assert_eq!(
        edit,
        serde_json::to_string(&app.reserve.as_ref().unwrap().draft).unwrap()
    );
}

#[test]
fn incomplete_calendars_never_offer_slots_and_removal_preserves_event_identity() {
    let mut app = reader();
    let plan = &mut app.state.planning;
    let block = Event {
        kind: "block".into(),
        id: "reserved".into(),
        revision: 3,
        task: Some(app.task.clone()),
        calendar: "Work".into(),
        start: "2026-12-18T08:00".into(),
        end: "2026-12-18T09:00".into(),
        ..Default::default()
    };
    plan.events.push(block.clone());
    let mut moving =
        Dialog::open(plan, &app.state.todos[0], "move-block", "", Some(&block)).unwrap();
    assert_eq!(moving.slots.first().unwrap().start, block.start);
    moving.preview("2026-12-18T08:15".into()).unwrap();
    assert_eq!(moving.draft.event.as_ref().unwrap().revision, 3);
    plan.calendars[0].stale = true;
    plan.calendars[0].last_success = "2026-12-17T12:00".into();
    let mut removal =
        Dialog::open(plan, &app.state.todos[0], "remove-block", "", Some(&block)).unwrap();
    assert_eq!(
        removal
            .key(plan, &app.state.todos[0], Key::Enter.into())
            .unwrap(),
        Step::Submit
    );
    assert_eq!(removal.draft.event.as_ref().unwrap().id, "reserved");
    app.begin_reserve("block", "").unwrap();
    let view = screen(&app, 72, 15);
    assert!(
        view.contains("Availability incomplete") && view.contains("12:00"),
        "{view}"
    );
    assert!(app.reserve.as_ref().unwrap().slots.is_empty());
}

#[test]
fn short_terminal_conflicts_title_edit_and_cancellation() {
    let mut app = reader();
    app.begin_reserve("block", "30").unwrap();
    keys(&mut app, "m11:15\n");
    let view = screen(&app, 46, 9);
    assert!(
        view.contains("Calendar conflict") && !view.contains("No calendar conflicts"),
        "{view}"
    );
    assert!(press(&mut app, Key::Enter).is_err());
    keys(&mut app, "m10:30\ntNew title\x1b");
    let view = screen(&app, 46, 9);
    assert!(
        view.contains("Plan delivery") && view.contains("No calendar conflicts"),
        "{view}"
    );
    keys(&mut app, "tFirst draft\n");
    assert!(screen(&app, 46, 9).contains("First draft"));
    app.state.planning.calendars[2].stale = true;
    let view = screen(&app, 46, 9);
    assert!(
        view.contains("Availability incomplete") && !view.contains("No calendar conflicts"),
        "{view}"
    );
    let count = app.state.planning.events.len();
    let esc = KeyEvent::new(Key::Esc, KeyModifiers::NONE);
    app.key(Path::new("/no-socket"), esc).unwrap();
    assert_eq!(app.reserve.as_ref().unwrap().page, Page::Slots);
    app.key(Path::new("/no-socket"), esc).unwrap();
    assert!(app.reserve.is_none());
    assert_eq!(app.state.planning.events.len(), count);
    assert_eq!(app.task, "PILOT-1");
    assert!(!app.disconnected);
}

#[test]
fn rejected_preview_refreshes_slots_before_another_confirmation() {
    let mut app = reader();
    app.begin_reserve("block", "45").unwrap();
    keys(&mut app, "\n");
    let d = app.reserve.as_mut().unwrap();
    let event = d.draft.event.as_ref().unwrap().clone();
    app.state.planning.events.push(event.clone());
    assert!(d.reload(&app.state));
    assert_eq!(d.page, Page::Slots);
    assert!(d.slots.iter().all(|slot| slot.start >= event.end));
    app.state.todos[0].revision += 1;
    assert!(!d.reload(&app.state));
}
