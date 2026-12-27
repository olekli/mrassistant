use super::super::display_tests::{reader, render_size};
use super::*;
use serde_json::json;

fn overview(mode: Mode) -> App {
    let mut app = reader();
    app.mode = mode;
    app.state.todos[0].context = "studio".into();
    app.state.todos[0].project = Some("Catalogue".into());
    app.state.todos[0].parent = Some("PILOT-2".into());
    app.state.todos[0].note = Some("Print proof".into());
    app.state.todos[0].checklist =
        serde_json::from_value(json!([{"text":"Proof","done":true}])).unwrap();
    app.state.todos.push(serde_json::from_value(json!({
        "key":"PILOT-3", "title":"Plan delivery", "priority":2, "completed":false,
        "context":"personal", "revision":1, "summary":"", "notes":[], "checklist":[], "sync":"synced"
    })).unwrap());
    app.state.planning = serde_json::from_value(json!({
        "today":"2026-12-17", "now":"2026-12-17T10:15", "timezone":"Europe/Berlin",
        "windows":{"PILOT-1":{"mode":"only","names":["Calls"],"minutes":45}},
        "calendars":[
            {"name":"Studio","contexts":["studio"],"writable":true},
            {"name":"Shared","contexts":["pilot","studio"],"writable":true},
            {"name":"Home","contexts":["personal"]}
        ],
        "events":[
            {"id":"a","calendar":"Shared","title":"Print review","kind":"busy","recurring":true,
                "start":"2026-12-17T10:00","end":"2026-12-17T10:30","location":"Hall"},
            {"id":"b","calendar":"Studio","title":"Print review","kind":"busy",
                "start":"2026-12-17T10:25","end":"2026-12-17T11:00"},
            {"id":"cancelled","calendar":"Studio","title":"Cancelled","kind":"cancelled",
                "start":"2026-12-17T10:30","end":"2026-12-17T11:00"},
            {"id":"w","title":"Calls","kind":"window","start":"2026-12-17T09:00","end":"2026-12-17T12:00"},
            {"id":"c","calendar":"Studio","title":"Call seller","kind":"block","task":"PILOT-1",
                "start":"2026-12-17T11:00","end":"2026-12-17T11:45"},
            {"id":"d","calendar":"Home","title":"Holiday","kind":"free","all_day":true,
                "start":"2026-12-16T00:00","end":"2026-12-19T00:00"}
        ]
    })).unwrap();
    app.state.planning.rank(&app.state.todos).unwrap();
    app.overview_step(0);
    app
}

fn screen(app: &App, width: u16) -> String {
    render_size(app, width, 34)
        .content()
        .chunks(width.into())
        .map(|row| row.iter().map(|c| c.symbol()).collect::<String>())
        .collect::<Vec<_>>()
        .join("\n")
}

#[test]
fn briefing_orders_open_work_by_deadline_then_priority_across_year_end() {
    let mut app = overview(Mode::Briefing);
    app.state.planning.today = "2026-12-31".into();
    app.state.todos[0].deadline = Some("2027-01-02".into());
    app.state.todos[0].scheduled = Some("2026-12-31".into());
    for (key, deadline, priority) in [
        ("due-low", "2026-12-31", 4),
        ("tomorrow", "2027-01-01", 1),
        ("late-high", "2026-12-30", 1),
        ("due-high", "2026-12-31", 1),
        ("late-low", "2026-12-29", 4),
        ("done", "2026-12-01", 1),
    ] {
        app.state.todos.push(
            serde_json::from_value(json!({
                "key":key, "title":key, "priority":priority, "deadline":deadline,
                "completed":key == "done", "context":"studio", "revision":1,
                "summary":"", "notes":[], "checklist":[], "sync":"synced"
            }))
            .unwrap(),
        );
    }
    app.state.planning.rank(&app.state.todos).unwrap();
    app.open_global_briefing().unwrap();
    assert_eq!(
        app.briefs()
            .iter()
            .map(|b| (b.task.key.as_str(), b.section.label()))
            .collect::<Vec<_>>(),
        [
            ("late-low", "Overdue"),
            ("late-high", "Overdue"),
            ("due-high", "Due today"),
            ("due-low", "Due today"),
            ("tomorrow", "Due tomorrow"),
            ("PILOT-1", "Later"),
            ("PILOT-3", "No deadline"),
            ("PILOT-2", "No deadline"),
        ]
    );
    assert_eq!(app.overview_task().unwrap().key, "late-low");
    app.overview_step(2);
    assert_eq!(app.overview_task().unwrap().key, "due-high");
    app.overview_find(Some("Due tomorrow"), false).unwrap();
    assert_eq!(app.overview_task().unwrap().key, "tomorrow");
    for (mono, width) in [(false, 120), (true, 54)] {
        app.monochrome = mono;
        let view = screen(&app, width);
        for heading in [
            "Overdue · 2",
            "Due today · 2",
            "Due tomorrow · 1",
            "Later · 1",
            "No deadline · 2",
        ] {
            assert!(view.contains(&format!("{heading} ─")), "{view}");
        }
        assert!(view.contains("8 tasks · 2 overdue"), "{view}");
        assert!(view.contains("2 Jan 2027"), "{view}");
    }
    app.state.planning.today = "2027-01-01".into();
    app.state.planning.rank(&app.state.todos).unwrap();
    app.overview_step(0);
    assert_eq!(app.overview_task().unwrap().key, "tomorrow");
    let view = screen(&app, 120);
    assert!(view.contains("Overdue · 4") && view.contains("Due today · 1"));
    assert!(view.contains("Due tomorrow · 1") && view.contains("Later · No tasks"));
}

#[test]
fn briefing_shows_empty_sections_without_adding_cursor_stops() {
    let mut app = overview(Mode::Briefing);
    app.state.todos[0].deadline = Some("2026-12-17".into());
    app.state.planning.rank(&app.state.todos).unwrap();
    app.overview_step(0);
    let view = screen(&app, 70);
    let headings: Vec<_> = view
        .lines()
        .filter_map(|line| line.split_once(" ─").map(|(label, _)| label.trim()))
        .collect();
    assert_eq!(
        headings,
        [
            "Overdue · No tasks",
            "Due today · 1",
            "Due tomorrow · No tasks",
            "Later · No tasks",
            "No deadline · 2",
        ]
    );
    assert_eq!(app.overview_task().unwrap().key, "PILOT-1");
    app.overview_step(1);
    assert_eq!(app.overview_task().unwrap().key, "PILOT-3");
    app.overview_step(-1);
    assert_eq!(app.overview_task().unwrap().key, "PILOT-1");

    app.monochrome = true;
    app.overview_filter("context:bestellungen").unwrap();
    let empty = screen(&app, 54);
    assert_eq!(empty.matches("· No tasks ─").count(), 5, "{empty}");
    assert!(empty.contains("0 tasks") && empty.contains("No open tasks"));
    app.overview_step(1);
    assert!(app.overview_task().is_none());
    app.overview_filter("all").unwrap();
    assert_eq!(app.briefs().len(), 3);
}

#[test]
fn briefing_reconciles_identity_after_task_changes_and_empty_filters() {
    let mut app = overview(Mode::Briefing);
    assert_eq!(app.context(), "pilot");
    assert_eq!(app.overview_task().unwrap().key, "PILOT-1");
    assert_eq!(app.briefs().len(), 3);
    app.overview_filter("attention").unwrap();
    assert_eq!(app.briefs().len(), 2);
    app.overview_find(Some("delivery"), false).unwrap();
    app.overview_find(None, false).unwrap();
    assert_eq!(app.overview_task().unwrap().key, "PILOT-3");
    assert_eq!(app.briefs().len(), 2);
    app.overview_find(None, true).unwrap();
    app.overview_filter("all").unwrap();
    assert_eq!(app.briefs().len(), 3);
    app.state.todos[0].completed = true;
    // A formerly last task is reranked above the old cursor.
    app.state.todos[1].deadline = Some("2026-12-12".into());
    app.state.planning.rank(&app.state.todos).unwrap();
    app.overview_step(0);
    assert_eq!(app.overview_task().unwrap().key, "PILOT-3");
    app.state.todos[2].completed = true;
    app.overview_step(0);
    assert_eq!(app.overview_task().unwrap().key, "PILOT-2");
    app.overview_filter("context:studio").unwrap();
    assert!(app.overview_task().is_none());
    assert_eq!(app.context(), "pilot");
    app.disconnected = true;
    let text = screen(&app, 70);
    assert!(text.contains("Offline") && text.contains("No open tasks"));
    app.overview_filter("attention").unwrap();
    assert_eq!(app.overview_task().unwrap().key, "PILOT-2");
}

#[test]
fn return_reminder_uses_the_orders_policy_and_respects_the_briefing_scope() {
    let mut app = overview(Mode::Briefing);
    app.state.status.live = Some(json!({}));
    app.state.ledger.orders.push(crate::prototype::Order {
        items: vec![crate::prototype::OrderItem {
            reminder: true,
            return_by: Some("2026-12-19".into()),
            ..Default::default()
        }],
        ..Default::default()
    });
    let orders = app
        .state
        .policies
        .iter_mut()
        .find(|p| p.ledger.as_deref() == Some("orders"))
        .unwrap();
    orders.name = "orders".into();
    app.overview.briefing_context = Some("orders".into());
    assert!(screen(&app, 120).contains("2026-12-19 · orders → Ledger"));
    app.overview.briefing_context = Some(crate::prototype::FINANCE.into());
    assert!(!screen(&app, 120).contains("Returns due"));
}

#[test]
fn briefing_keeps_dates_and_planning_context_in_narrow_previews() {
    let mut app = overview(Mode::Briefing);
    for width in [54, 100, 145] {
        let view = screen(&app, width);
        for label in [
            "All contexts",
            "Reserved today",
            "Catalogue / File receipt",
            "Fri 18 Dec 10:00 Europe/Berlin",
            "Mon 21 Dec",
            "Only Calls",
            "11:00–11:45",
            "Print proof",
            "1/1 complete",
        ] {
            assert!(view.contains(label), "missing {label} at {width}: {view}");
        }
    }
    app.state.planning.events[4].start = "2026-12-17T14:00".into();
    app.state.planning.events[4].end = "2026-12-17T14:45".into();
    assert!(screen(&app, 100).contains("allowed window"));
    app.state.todos[0].scheduled = Some("2027-01-01T11:00:31+01:00".into());
    assert!(screen(&app, 100).contains("Fri 1 Jan 2027 11:00:31+01:00"));
}

#[test]
fn moved_occurrence_stays_selected_across_days_on_refresh() {
    let mut app = overview(Mode::Calendar);
    app.state.planning.events[0].start = "2026-12-19T13:15".into();
    app.state.planning.events[0].end = "2026-12-19T14:00".into();
    app.overview_step(0);
    assert_eq!(app.overview.appointments.key(), Some("2026-12-19/a"));
    app.overview_date("2026-12-14").unwrap();
    app.overview_day(1);
    assert_eq!(app.overview.start.unwrap().to_string(), "2026-12-15");
}

#[test]
fn agenda_uses_half_open_days_and_stable_occurrence_identity() {
    let mut app = overview(Mode::Calendar);
    let ids = |app: &App| {
        app.appointments()
            .into_iter()
            .map(|a| a.event.id.clone())
            .collect::<Vec<_>>()
    };
    assert_eq!(ids(&app), ["d", "a", "b", "c", "d"]);
    assert_eq!(app.overview_event().unwrap().id, "a");
    let view = screen(&app, 112);
    for label in [
        "Today",
        "now 10:15",
        "Next",
        "Overlaps",
        "pilot, studio",
        "Hall",
        "Recurs",
    ] {
        assert!(view.contains(label), "missing {label}: {view}");
    }
    app.overview_find(Some("PRINT"), false).unwrap();
    app.overview_find(None, false).unwrap();
    assert_eq!(app.overview_event().unwrap().id, "b");
    app.overview_filter("context:studio").unwrap();
    assert_eq!(ids(&app), ["a", "b", "c"]);
    app.overview_filter("calendar:Studio").unwrap();
    assert_eq!(ids(&app), ["b", "c"]);
    assert!(screen(&app, 85).contains("Overlaps"));
    app.overview_step(1);
    assert_eq!(app.overview_task().unwrap().key, "PILOT-1");
    assert!(!screen(&app, 85).contains("Overlaps"));
    app.overview_filter("windows").unwrap();
    assert!(screen(&app, 85).contains("Window · Calls"));
    assert_eq!(ids(&app), ["b", "c"]);
    app.overview_select_event("d");
    assert_eq!(app.overview_event().unwrap().id, "d");
    app.overview_step(isize::MAX);
    assert_eq!(app.overview.appointments.key(), Some("2026-12-18/d"));
    app.overview_day(1);
    assert_eq!(app.overview.start.unwrap().to_string(), "2026-12-19");
    assert!(app.overview_event().is_none());
    app.overview_day(-1);
    assert_eq!(ids(&app), ["d"]);
    app.overview_date("today").unwrap();
    assert!(app.overview_date("2026-02-31").is_err());
    assert_eq!(app.overview_event().unwrap().id, "a");
    app.overview_date("2026-12-25").unwrap();
    app.state.planning.calendars[0].stale = true;
    app.state.planning.calendars[0].last_success = "2026-12-16T14:20".into();
    let empty = screen(&app, 90);
    assert!(
        empty.contains("Availability incomplete")
            && empty.contains("Studio")
            && empty.contains("14:20")
    );
    assert_eq!(app.context(), "pilot");
}

#[test]
fn grouped_rows_keep_heading_and_selection_when_scrolled() {
    let mut rows = Rows::default();
    rows.group("Today".into());
    for i in 1..=15 {
        rows.push(i.to_string().into(), i == 12);
    }
    let (page, position) = rows.window(5);
    assert_eq!(page[0].to_string(), "Today");
    assert_eq!(page[position.unwrap()].to_string(), "12");
}

#[test]
fn briefings_never_end_a_page_with_a_heading_for_hidden_tasks() {
    let app = overview(Mode::Briefing);
    let (page, position) = app.briefing_index(60).rows.window(6);
    assert_eq!(page.len(), 5);
    assert!(page[3].to_string().contains("Later · 1"));
    assert!(
        page[position.unwrap()]
            .to_string()
            .contains("Plan delivery")
    );
}

#[test]
fn reaching_the_last_task_reveals_trailing_empty_sections() {
    let mut app = overview(Mode::Briefing);
    for task in &mut app.state.todos {
        task.deadline = Some("2026-12-16".into());
    }
    app.overview_step(isize::MAX);
    let (page, position) = app.briefing_index(60).rows.window(6);
    assert_eq!(position, Some(1));
    assert!(page[0].to_string().contains("Overdue · 3"));
    assert!(page[1].to_string().contains("File receipt"));
    assert!(
        page[2..]
            .iter()
            .all(|l| l.to_string().contains("· No tasks"))
    );
    assert!(page[5].to_string().contains("No deadline · No tasks"));
}
