use super::*;
use crate::prototype::ui::display_tests::{reader, render_size};
use serde_json::json;

fn press(app: &mut App, key: Key) {
    assert!(
        !app.key(Path::new("/nonexistent-pilot"), key.into())
            .unwrap()
    );
}

fn type_text(app: &mut App, text: &str) {
    for ch in text.chars() {
        press(app, Key::Char(ch));
    }
}

fn screen(app: &App, width: u16) -> String {
    render_size(app, width, 28)
        .content()
        .chunks(width.into())
        .map(|r| r.iter().map(|c| c.symbol()).collect::<String>())
        .collect::<Vec<_>>()
        .join("\n")
}

#[test]
fn both_keymaps_keep_local_triage_and_scoped_repeat_separate_from_mail() {
    for vim in [false, true] {
        let mut app = reader();
        app.vim = vim;
        app.mode = Mode::Triage;
        for m in &mut app.state.messages {
            m.issue = None;
            m.mail.seen = false;
            m.resolve_triage(&app.state.policies);
        }
        let mut elsewhere = reader().state.messages.remove(0);
        elsewhere.mail.id = "elsewhere".into();
        elsewhere.mail.subject = "Friday option".into();
        app.state.messages.push(elsewhere);
        type_text(&mut app, "/FRIDAY");
        assert!(screen(&app, 80).contains("Find in Triage"));
        press(&mut app, Key::Enter);
        assert_eq!(app.mode, Mode::Triage);
        assert_eq!(app.selected, "reply");
        assert_eq!(app.notice, "Match 1 of 1");
        type_text(&mut app, "/options");
        press(&mut app, Key::Enter);
        type_text(&mut app, "n");
        assert_eq!(app.selected, "reply");
        type_text(&mut app, "N");
        assert_eq!(app.selected, "first");
        assert!(!app.triage_dirty());
    }
}

#[test]
fn global_cancel_preserves_the_reader_and_slashes_in_text_are_literal() {
    for vim in [false, true] {
        for mode in [
            Mode::Triage,
            Mode::Mail,
            Mode::Task,
            Mode::Ledger,
            Mode::Calendar,
            Mode::Briefing,
        ] {
            let mut app = reader();
            app.vim = vim;
            if mode == Mode::Ledger {
                let orders = app.contexts().position(|c| c == "bestellungen").unwrap();
                app.context_index = orders;
            }
            app.mode = mode;
            app.detail = true;
            app.scroll = 3;
            type_text(&mut app, "//Receipt");
            let rendered = screen(&app, 80);
            assert!(rendered.contains("// Receipt") && rendered.contains("File receipt"));
            assert!(screen(&app, 38).contains("Global search"));
            render_size(&app, 5, 3);
            press(&mut app, Key::Esc);
            assert!(app.input.is_none() && app.detail);
            assert_eq!(app.mode, mode);
            assert_eq!(app.scroll, 3);
            assert_eq!(app.selected, "first");
        }
    }
    let mut app = reader();
    type_text(&mut app, "//");
    press(&mut app, Key::Backspace);
    assert!(screen(&app, 88).contains("Search mail in pilot"));
    type_text(&mut app, "https://x.test/");
    let input = app.input.as_ref().unwrap();
    assert!(input.spotlight.is_none());
    assert_eq!(input.text(), "https://x.test/");
    press(&mut app, Key::Esc);
    type_text(&mut app, ":message-note //same");
    assert_eq!(app.input.as_ref().unwrap().text(), "message-note //same");
}

#[test]
fn global_mail_prefers_the_current_membership_and_otherwise_opens_its_context() {
    let mut app = reader();
    app.state.messages[1].contexts.push("studio".to_owned());
    app.change_context(1).unwrap();
    type_text(&mut app, "//Friday option");
    press(&mut app, Key::Enter);
    assert_eq!(app.context(), "studio");
    assert_eq!(app.mode, Mode::Mail);
    assert_eq!(app.selected, "reply");
    assert_eq!(app.messages().len(), 1);
    type_text(&mut app, "//Oak Studio");
    press(&mut app, Key::Enter);
    assert_eq!(app.context(), "pilot");
    assert_eq!(app.selected, "first");
}

#[test]
fn explicit_destinations_override_the_original_messages_task_and_context() {
    let mut app = reader();
    app.vim = true;
    app.state.todos[1].context = "studio".into();
    app.state.todos[1].completed = true;
    app.state.todos[1].project = Some("Proofs".into());
    app.state.todos[1].checklist =
        serde_json::from_value(json!([{"done":false, "text":"Überweisung"}])).unwrap();
    app.state.policies[1].default_view = "Task".into();
    type_text(&mut app, "//studio");
    let rendered = screen(&app, 88);
    assert!(rendered.contains("Context   studio") && rendered.contains("✓ File receipt"));
    press(&mut app, Key::Enter);
    assert_eq!(app.context(), "studio");
    assert_eq!(app.mode, Mode::Task);
    type_text(&mut app, "zM");
    assert!(app.folded_project().is_some());
    type_text(&mut app, "//pilot");
    press(&mut app, Key::Enter);
    assert_eq!(app.mode, Mode::Mail);
    app.selected = "first".into();
    assert_eq!(app.linked_task().unwrap().key, "PILOT-1");
    type_text(&mut app, "//überweisung");
    press(&mut app, Key::Enter);
    assert_eq!(app.context(), "studio");
    assert!(app.task_focus() && !app.detail && app.folded_project().is_none());
    assert_eq!(app.todo().unwrap().key, "PILOT-2");
    type_text(&mut app, "//pilot-1");
    press(&mut app, Key::Enter);
    assert_eq!(app.context(), "pilot");
    assert_eq!(app.todo().unwrap().key, "PILOT-1");
}

#[test]
fn global_results_reveal_filtered_ledger_items_and_appointments() {
    let mut app = reader();
    app.state.ledger.orders = serde_json::from_value(json!([{
        "key":"AB-12", "merchant":"Sample shop", "amount":"42", "delivery":"delivered",
        "payment":"paid", "refund":"", "invoices":[], "messages":[], "attention":[],
        "instructions":"", "active":false, "items":[{"name":"Ceramic mug","amount":"42",
        "delivery":"delivered", "estimated":false, "status":"open"}]
    }]))
    .unwrap();
    app.state.planning.today = "2026-12-17".into();
    app.state.planning.events = serde_json::from_value(json!([
        {"id":"cancel", "kind":"cancelled", "title":"Book fair"},
        {"id":"visit", "kind":"busy", "title":"Book fair", "calendar":"Shared",
        "start":"2027-01-29T10:00","end":"2027-01-29T11:00"}
    ]))
    .unwrap();
    type_text(&mut app, "//bestellungen");
    press(&mut app, Key::Enter);
    assert_eq!(app.mode, Mode::Task);
    type_text(&mut app, " ml");
    press(&mut app, Key::Enter);
    assert_eq!(app.mode, Mode::Ledger);
    app.set_ledger_filter("payments").unwrap();
    type_text(&mut app, "//mug");
    press(&mut app, Key::Enter);
    assert_eq!(app.selected_order().unwrap().key, "AB-12");
    assert_eq!(app.ledger_filter(), "orders");
    assert!(screen(&app, 145).contains("Ceramic mug"));
    type_text(&mut app, "//Book fair");
    press(&mut app, Key::Enter);
    assert_eq!(app.mode, Mode::Calendar);
    assert_eq!(app.overview_event().unwrap().id, "visit");
}

#[test]
fn arrows_tab_and_paste_select_only_the_displayed_result() {
    let mut app = reader();
    type_text(&mut app, "//");
    press(&mut app, Key::Down);
    app.input.as_mut().unwrap().insert("PILOT-");
    press(&mut app, Key::Tab);
    press(&mut app, Key::Up);
    press(&mut app, Key::Down);
    press(&mut app, Key::Enter);
    assert_eq!(app.todo().unwrap().key, "PILOT-2");
    type_text(&mut app, "//Friday");
    press(&mut app, Key::Enter);
    assert_eq!(app.mode, Mode::Mail);
    assert_eq!(app.selected, "reply");
}

#[test]
fn search_works_in_help_without_affecting_the_underlying_selection() {
    let mut app = reader();
    app.vim = true;
    type_text(&mut app, "?");
    screen(&app, 85);
    type_text(&mut app, "/deadline");
    press(&mut app, Key::Enter);
    assert!(app.notice.starts_with("Match "));
    assert!(app.preview.is_some());
    type_text(&mut app, "//studio");
    press(&mut app, Key::Esc);
    assert!(app.preview.is_some());
    assert_eq!(app.context(), "pilot");
}
