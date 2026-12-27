use super::super::display_tests::{reader, render_size};
use super::*;
use serde_json::json;

fn triage() -> App {
    let mut app = reader();
    app.mode = Mode::Triage;
    let m = &mut app.state.messages[0];
    m.issue = None;
    m.mail.seen = false;
    m.mail.from = "Oak Studio <news@oak.test>".into();
    m.resolve_triage(&app.state.policies);
    app
}

fn choose(app: &mut App, line: &str) {
    app.begin(line).unwrap();
    app.submit(Path::new("/nonexistent-pilot")).unwrap();
}

fn screen(app: &App, width: u16, height: u16) -> String {
    render_size(app, width, height)
        .content()
        .chunks(usize::from(width))
        .map(|row| row.iter().map(|c| c.symbol()).collect::<String>())
        .collect::<Vec<_>>()
        .join("\n")
}

#[test]
fn staged_rows_look_read_only_in_triage() {
    let mut app = triage();
    app.state.messages[0].note = Some("Desk order".into());
    let blank = screen(&app, 135, 32);
    assert!(blank.contains("Undecided"));
    assert!(
        blank
            .lines()
            .any(|r| r.contains(" N ") && r.contains("Desk delivery"))
    );
    assert!(!blank.contains("W Apply"));

    choose(&mut app, "needs-reply Confirm Friday");
    let chosen = screen(&app, 135, 32);
    let row = chosen.lines().find(|r| r.contains("[Reply]")).unwrap();
    assert!(row.contains(" ✓ ") && row.contains("Desk delivery"));
    assert!(app.message().unwrap().unread());
    assert!(chosen.contains("1 staged") && chosen.contains("W Apply"));
    let from = chosen.lines().find(|r| r.contains("From:")).unwrap();
    assert!(from.find("Needs reply").unwrap() > usize::from(READING_COLUMNS));
    assert!(
        chosen
            .lines()
            .any(|r| r.contains("│") && r.contains("Confirm Friday"))
    );
    assert!(
        chosen
            .lines()
            .any(|r| r.contains("│") && r.contains("Desk order"))
    );
    assert!(chosen.contains(":clear Clear   : Replace") && !chosen.contains(":edit"));
    assert!(chosen.contains(&app.body));

    choose(&mut app, "assign-task PILOT-1");
    let revised = screen(&app, 135, 32);
    assert!(!revised.contains("[Reply]") && !revised.contains("Confirm Friday"));
    assert!(revised.contains("[Link]") && revised.contains("PILOT-1 · Plan delivery"));
    app.mode = Mode::Mail;
    let history = screen(&app, 135, 32);
    assert!(!history.contains("[Link]") && !history.contains("Link task"));
    assert!(
        history
            .lines()
            .any(|r| r.contains(" N ") && r.contains("Desk delivery"))
    );
}

#[test]
fn similar_default_explains_the_rule_and_can_be_cleared() {
    let mut app = triage();
    app.state.messages[0].similar_ignored = true;
    app.state.status.live = Some(json!({"similarity":{"threshold":0.91}}));
    for width in [62, 160] {
        let suggested = screen(&app, width, 32);
        assert!(
            suggested
                .lines()
                .any(|r| r.contains(" ✓ ") && r.contains("[~Ignore]"))
        );
        assert!(suggested.contains("[~Ignore]") && !suggested.contains("[Similar]"));
        assert!(suggested.contains("Ignore · default"));
        assert!(suggested.contains("trial example from news@oak.test"));
        assert!(suggested.contains("cosine ≥ 0.91"));
    }

    choose(&mut app, "clear");
    let cleared = screen(&app, 135, 32);
    assert!(
        cleared
            .lines()
            .any(|r| r.contains(" N ") && r.contains("[Similar]"))
    );
    assert!(cleared.contains("[Similar]") && cleared.contains("Undecided"));
    assert!(!cleared.contains("[~Ignore]") && !cleared.contains("Ignore · default"));
}

#[test]
fn long_notes_leave_room_to_revise_and_read_on_small_screens() {
    let mut app = triage();
    choose(
        &mut app,
        &format!("needs-action {}", "Check details. ".repeat(100)),
    );
    for width in [62, 108, 135] {
        let short = screen(&app, width, 24);
        assert!(short.contains("Needs action") && short.contains("Check details."));
        assert!(short.contains("W Apply") && short.contains(":clear"));
        assert!(short.contains("…") && short.contains("Subject:"));
    }
}
