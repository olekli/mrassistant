use super::{App, Message, Mode, Snapshot, theme};
use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use ratatui::{
    Terminal,
    backend::TestBackend,
    buffer::{Buffer, Cell},
    style::{Color, Modifier},
};
use serde_json::json;
use std::path::Path;
use unicode_width::UnicodeWidthStr;

pub(super) fn reader() -> App {
    let message = |id: &str, from: &str, subject: &str, seen: bool| {
        json!({
            "id": id, "thread": "desk", "fingerprint": id, "revision": 1,
            "from": from, "to": "Alex", "cc": "", "subject": subject,
            "date": "Wed, 16 Dec 2026 09:00:00 +0100", "timestamp": 1797408000,
            "seen": seen, "reviewed": false, "issue": "PILOT-1",
            "contexts":["pilot"], "reviewed_contexts":[], "triage_contexts":[], "ignored":false,
            "summary": "Delivery options", "route": if seen { "classified" } else { "thread" }
        })
    };
    let snapshot: Snapshot = serde_json::from_value(json!({
        "status": {"pending": 0, "held": 0, "updates": 0, "automatic": false},
        "projects": [],
        "messages": [
            message("first", "Oak Studio", "Desk delivery", true),
            message("reply", "Mira Klein", "Friday option", false)
        ],
        "todos": [
            {"key": "PILOT-1", "priority": 1, "completed": false, "title": "Plan delivery",
             "context":"pilot", "revision":1, "checklist":[],
             "summary": "Call Mira", "notes": [], "sync": "synced",
             "scheduled": "2026-12-18T10:00:00 Europe/Berlin", "deadline": "2026-12-21"},
            {"key": "PILOT-2", "priority": 4, "completed": false, "title": "File receipt",
             "context":"pilot", "revision":1, "checklist":[],
             "summary": "Keep a copy", "notes": [], "sync": "synced"}
        ]
    }))
    .unwrap();
    let mut app = App::new(snapshot);
    app.mode = Mode::Mail;
    app.selected = "first".into();
    app.body_id = "first".into();
    app.body = "The desk is ready.".into();
    app
}

fn render(app: &App, width: u16) -> Buffer {
    render_size(app, width, 32)
}

pub(super) fn render_size(app: &App, width: u16, height: u16) -> Buffer {
    let mut terminal = Terminal::new(TestBackend::new(width, height)).unwrap();
    terminal.draw(|frame| app.render(frame)).unwrap();
    terminal.backend().buffer().clone()
}

fn text(row: &[Cell]) -> String {
    row.iter().map(Cell::symbol).collect()
}

fn find_row<'a>(screen: &'a Buffer, label: &str) -> (usize, &'a [Cell]) {
    screen
        .content()
        .chunks(screen.area.width.into())
        .enumerate()
        .find(|(_, row)| text(row).contains(label))
        .unwrap_or_else(|| panic!("Missing {label:?} in {screen:?}"))
}

fn assert_color(row: &[Cell], label: &str, color: Color) {
    let line = text(row);
    let start = line
        .split_once(label)
        .unwrap_or_else(|| panic!("Missing {label:?} in {line:?}"))
        .0
        .width();
    for cell in &row[start..start + label.width()] {
        assert_eq!(cell.fg, color, "Wrong color for {label:?} in {line:?}");
    }
}

#[test]
fn strict_mail_is_labeled_and_never_eligible_for_codex_insertion() {
    let mut app = reader();
    app.state.policies[1].gdpr_strict = true;
    assert!(!app.vibe());
    assert!(app.check_task_selection(&app.state.todos[0]).is_ok());
    app.state.messages[0].contexts.push("studio".to_owned());
    assert!(!app.permits_session_mail(app.message().unwrap()));
    assert!(app.check_task_selection(&app.state.todos[0]).is_err());
    app.state.messages[0].contexts = vec!["studio".into()];
    app.state.messages[0].excluded_contexts = vec!["pilot".into(), "personal".into()];
    app.context_index = 1;
    assert!(app.vibe());
    assert!(app.permits_session_mail(app.message().unwrap()));
    let screen = render(&app, 135);
    let (_, row) = find_row(&screen, "Additional matches (excluded by strict policy)");
    assert!(text(row).contains("pilot, personal"));
    // Both global views must switch to the task's own context first.
    for mode in [Mode::Briefing, Mode::Calendar] {
        app.mode = mode;
        assert!(app.check_task_selection(&app.state.todos[0]).is_err());
    }
}

#[test]
fn an_in_place_policy_change_invalidates_the_reader_even_with_the_same_context_names() {
    let mut app = reader();
    let mut updated = reader().state;
    updated.policies[0].gdpr_strict = true;
    assert!(app.replace_snapshot(updated).is_err());
    assert!(app.disconnected);
    assert!(!app.policy().gdpr_strict);
}

#[test]
fn mail_selection_overrides_tags_and_status_separates_index_from_headers() {
    let screen = render(&reader(), 135);
    let (parent, selected) = find_row(&screen, "Oak Studio");
    let (reply, new) = find_row(&screen, "Mira Klein");
    let (divider, status) = find_row(&screen, "Mail · pilot");
    assert!(parent < reply && reply < divider);
    assert_eq!((selected[0].symbol(), selected[0].fg), ("▌", theme::KEY));
    assert_eq!(selected[0].bg, theme::FOCUS);
    assert!(
        selected[1..]
            .iter()
            .all(|c| c.fg == theme::MARK && c.bg == theme::FOCUS)
    );
    assert_color(new, "Mira Klein", theme::INK);
    assert_color(new, "N", theme::KEY);
    assert_color(new, "└─", theme::QUIET);
    assert_color(new, "[PILOT-1]", theme::KEY);
    assert!(status.iter().all(|c| c.bg == theme::DIVIDER));
    assert_color(status, "Mail · pilot", theme::LABEL);
    assert_color(status, "Local only", theme::INK);
    for (field, color) in [
        ("From:", theme::LABEL),
        ("Subject:", theme::LABEL),
        ("Date:", theme::LABEL),
    ] {
        let (y, line) = find_row(&screen, field);
        assert!(y > divider);
        assert_color(line, field, color);
    }
}

#[test]
fn reading_column_wraps_wide_paragraphs_and_uses_narrow_panes() {
    let mut app = vim_reader();
    app.body = (0..60)
        .map(|i| format!("word{i:02}"))
        .collect::<Vec<_>>()
        .join(" ");
    for width in [184, 104, 72] {
        app.detail = true;
        let screen = render_size(&app, width, 48);
        let rows: Vec<_> = screen
            .content()
            .chunks(usize::from(width))
            .map(text)
            .filter(|row| row.contains("word"))
            .collect();
        let limit = usize::from(width.min(super::READING_COLUMNS));
        assert!(rows[0].starts_with("word00"));
        assert!(rows.iter().all(|row| row.trim().width() <= limit));
        assert!(rows[0].trim().width() + 7 >= limit);
        assert_eq!(
            rows.join(" ")
                .split_whitespace()
                .collect::<Vec<_>>()
                .join(" "),
            app.body
        );
    }
    app.detail = false;
    let screen = render_size(&app, 184, 48);
    assert_eq!(find_row(&screen, "Oak Studio").1[183].bg, theme::FOCUS);
    assert!(
        find_row(&screen, "word00").1[usize::from(super::READING_COLUMNS)..]
            .iter()
            .all(|c| c.symbol() == " ")
    );
    assert_eq!(app.body.lines().count(), 1);
}

#[test]
fn selection_is_visible_without_color() {
    let mut app = reader();
    app.monochrome = true;
    let screen = render(&app, 62);
    assert!(
        screen
            .content()
            .iter()
            .all(|cell| cell.fg == Color::Reset && cell.bg == Color::Reset)
    );
    for (name, selected) in [("Oak Studio", true), ("Mira Klein", false)] {
        let (_, row) = find_row(&screen, name);
        assert!(
            row.iter()
                .all(|cell| cell.modifier.contains(ratatui::style::Modifier::REVERSED) == selected)
        );
    }
}

#[test]
fn narrow_reader_opens_the_selected_message_on_enter() {
    let mut app = reader();
    let index = render(&app, 62);
    find_row(&index, "Oak Studio");
    find_row(&index, "Mira Klein");
    assert!(
        !index
            .content()
            .chunks(62)
            .any(|line| text(line).contains(&app.body))
    );
    app.key(
        Path::new("."),
        KeyEvent::new(KeyCode::Enter, KeyModifiers::NONE),
    )
    .unwrap();
    let detail = render(&app, 62);
    find_row(&detail, &app.body);
    assert_color(find_row(&detail, "Subject:").1, "Subject:", theme::LABEL);
}

#[test]
fn urgent_todo_keeps_its_deadline_when_only_one_date_fits() {
    let mut app = reader();
    app.mode = Mode::Task;
    app.task = "PILOT-2".into();
    for width in [135, 62] {
        let screen = render(&app, width);
        let (_, row) = find_row(&screen, "PILOT-1");
        assert_color(row, "P1", theme::WHEN);
        let line = text(row);
        assert!(line.contains("Deadline 2026-12-21"), "{line}");
        if width == 135 {
            assert!(line.contains("Scheduled 2026-12-18"), "{line}");
        } else {
            assert!(!line.contains("2026-12-18"), "{line}");
        }
    }
}

#[test]
fn triage_keeps_seven_rows_as_the_list_empties() {
    for width in [135, 62] {
        let mut app = reader();
        app.mode = Mode::Triage;
        for m in &mut app.state.messages {
            m.issue = None;
            m.mail.seen = false;
            m.resolve_triage(&app.state.policies);
        }
        let two = render(&app, width);
        let first = find_row(&two, "Oak Studio").0;
        let divider = find_row(&two, "Triage  1/2").0;
        assert_eq!(divider - first, 7);
        assert_eq!(first, 2);
        assert_eq!(find_row(&two, "From:").0, divider + 2);
        let rows: Vec<_> = two.content().chunks(usize::from(width)).collect();
        for i in [1, divider - 1, divider + 1] {
            assert!(
                rows[i]
                    .iter()
                    .all(|cell| cell.symbol() == " " && cell.bg == theme::PAPER)
            );
        }

        app.state.messages.pop();
        assert_eq!(find_row(&render(&app, width), "Triage  1/1").0, divider);

        app.state.messages.clear();
        app.selected.clear();
        let empty = render(&app, width);
        assert_eq!(find_row(&empty, "Triage  0/0").0, divider);
        assert_eq!(find_row(&empty, "No unread mail").0, divider + 2);
    }
}

#[test]
fn short_triage_preserves_the_preview_and_expanded_detail() {
    let mut app = reader();
    app.mode = Mode::Triage;
    app.state.messages[0].issue = None;
    app.state.messages[0].mail.seen = false;
    app.state.messages[0].resolve_triage(&app.state.policies);
    for width in [135, 62] {
        app.detail = false;
        let short = render_size(&app, width, 14);
        let first = find_row(&short, "Oak Studio").0;
        let divider = find_row(&short, "Triage  1/1").0;
        assert!((1..5).contains(&(divider - first)));
        assert!(find_row(&short, "Subject:").0 > divider);

        app.detail = true;
        let detail = render_size(&app, width, 14);
        assert_eq!(find_row(&detail, "Message  1/1").0, first);
        find_row(&detail, &app.body);
    }
}

#[test]
fn triage_requires_unread_unlinked_mail_in_this_context() {
    let mut app = reader();
    app.mode = Mode::Triage;
    assert!(app.messages().is_empty());
    for m in &mut app.state.messages {
        m.issue = None;
        m.resolve_triage(&app.state.policies);
    }
    assert_eq!(app.messages().len(), 1);
    let reply = &mut app.state.messages[1];
    reply.contexts.push("studio".into());
    reply.reviewed_contexts.push("pilot".into());
    reply.resolve_triage(&app.state.policies);
    assert!(app.messages().is_empty());
    app.context_index = 1;
    assert_eq!(app.messages()[0].mail.id, "reply");
    app.state.messages[1].ignored = true;
    app.state.messages[1].resolve_triage(&app.state.policies);
    assert!(app.messages().is_empty());
    app.mode = Mode::Mail;
    assert_eq!(app.messages().len(), 1);
    assert_eq!(app.messages()[0].mail.id, "reply");
    app.context_index = 0;
    assert_eq!(app.messages().len(), 2);
}

fn trial_reader() -> App {
    let mut app = reader();
    app.mode = Mode::Triage;
    let row = &mut app.state.messages[0];
    row.issue = None;
    row.mail.seen = false;
    row.mail.from = "Oak Studio <hello+news@Oak.test>".into();
    row.resolve_triage(&app.state.policies);
    app.state.page = Some(Default::default());
    app.state
        .page
        .as_mut()
        .unwrap()
        .ids
        .push(row.mail.id.clone());
    app.state.status.live = Some(json!({"similarity":{"enabled":true}}));
    app
}

#[test]
fn similarity_enrollment_remains_unavailable_for_strict_mail_even_in_vibe() {
    let mut app = trial_reader();
    app.prefer_vibe = true;
    app.state.policies[0].gdpr_strict = true;
    assert!(!app.completions().contains(&"ignore-similar"));
    app.state.policies[0].gdpr_strict = false;
    app.state.policies[1].gdpr_strict = true;
    app.state.messages[0].contexts.push("studio".into());
    assert!(!app.completions().contains(&"ignore-similar"));
    app.state.messages[0].similar_example = true;
    assert!(app.completions().contains(&"unignore-similar"));
}

#[test]
fn similarity_commands_require_an_eligible_sender_and_confirm_their_scope() {
    let dir = Path::new("/nonexistent-pilot");
    let mut app = trial_reader();
    let page = app.state.page.take();
    assert!(!app.completions().contains(&"ignore-similar"));
    app.state.page = page;
    let worker = app.state.status.live.take();
    assert!(!app.completions().contains(&"ignore-similar"));
    app.state.status.live = worker;
    assert!(app.completions().contains(&"ignore-similar"));
    assert!(!app.completions().contains(&"unignore-similar"));
    app.begin("ignore-si").unwrap();
    app.key(dir, KeyCode::Tab.into()).unwrap();
    app.key(dir, KeyCode::Enter.into()).unwrap();
    let screen = render_size(&app, 40, 12);
    for label in [
        ": ignore-similar",
        "Mistral",
        "unread mail",
        "hello+news@oak.test",
        "Enter / Esc",
    ] {
        find_row(&screen, label);
    }
    app.key(dir, KeyCode::Esc.into()).unwrap();
    assert!(app.input.is_none());
    assert!(app.message().unwrap().unread());
    assert!(app.message().unwrap().similarity_flag().is_none());
    app.mode = Mode::Mail;
    assert!(app.completions().contains(&"ignore-similar"));
    app.state.messages[0].mail.from = "Oak Studio".into();
    assert!(!app.completions().contains(&"ignore-similar"));
    app.state.messages[0].mail.from = "news@oak.test".into();
    app.state.messages[0].reviewed_contexts.push("pilot".into());
    assert!(!app.completions().contains(&"ignore-similar"));
    app.state.messages[0].similar_ignored = true;
    app.state.status.live = None;
    assert!(app.completions().contains(&"unignore-similar"));
    app.begin("unignore-similar").unwrap();
    app.key(dir, KeyCode::Enter.into()).unwrap();
    find_row(
        &render(&app, 120),
        "Clear all trial examples and flags for news@oak.test?",
    );
    app.key(dir, KeyCode::Esc.into()).unwrap();
    assert!(app.message().unwrap().similar_ignored);
}

#[test]
fn similarity_choices_style_only_triage_and_keep_failed_examples_actionable() {
    let mut app = trial_reader();
    for (example, pending, flagged, badge, explanation) in [
        (true, true, false, "[Pending]", "Preparing example"),
        (true, false, false, "[Failed]", "Could not prepare"),
        (true, false, true, "[Example]", "Example for similar mail"),
        (false, false, true, "[Similar]", "Matches an example"),
    ] {
        let row = &mut app.state.messages[0];
        row.similar_example = example;
        row.similarity_pending = pending;
        row.similar_ignored = flagged;
        row.resolve_triage(&app.state.policies);
        for mode in [Mode::Triage, Mode::Mail] {
            app.mode = mode;
            assert_eq!(app.messages().len(), 1);
            assert!(app.message().unwrap().unread());
            assert!(!app.completions().contains(&"ignore-similar"));
            for action in ["unignore-similar", "acknowledge", "ignore", "needs-reply"] {
                assert!(app.completions().contains(&action));
            }
            for width in [62, 135] {
                app.detail = false;
                let screen = render(&app, width);
                let flag = if mode == Mode::Triage && badge == "[Similar]" {
                    "[~Ignore]"
                } else {
                    badge
                };
                let (_, row) = find_row(&screen, flag);
                let staged = mode == Mode::Triage && (pending || flagged);
                assert!(text(row).contains(if staged { " ✓ " } else { " N " }));
                if example {
                    assert_eq!(text(row).contains("[~Ack]"), staged);
                }
                find_row(&screen, explanation);
                app.detail = true;
                let screen = render(&app, width);
                find_row(&screen, "Trial:");
                find_row(&screen, explanation);
                find_row(&screen, &app.body);
            }
        }
    }
}

#[test]
fn short_mail_and_task_lists_keep_the_reader_in_place() {
    let mut app = reader();
    for mode in [Mode::Mail, Mode::Task] {
        app.mode = mode;
        app.task = "PILOT-1".into();
        let label = if mode == Mode::Task {
            "Tasks  "
        } else {
            "Mail · pilot  "
        };
        for width in [62, 135] {
            let normal = render(&app, width);
            assert_eq!(
                find_row(&normal, label).0,
                if mode == Mode::Task { 7 } else { 9 }
            );
            let short = render_size(&app, width, 14);
            assert!((2..6).contains(&find_row(&short, label).0));
        }
    }
    app.state.todos.clear();
    let empty = render(&app, 135);
    assert_eq!(find_row(&empty, "Tasks  0/0").0, 7);
    assert_eq!(find_row(&empty, "No tasks here").0, 9);
}

#[test]
fn task_notes_take_priority_over_spacing_inside_task_details() {
    let mut app = reader();
    app.mode(Mode::Task).unwrap();
    let task = &mut app.state.todos[0];
    task.checklist =
        serde_json::from_value(json!([{"text": "Check delivery", "done": false}])).unwrap();
    task.notes.push("Ask for the delivery receipt.".into());
    // Eleven lines of task details fit above the correspondence area.
    let screen = render_size(&app, 135, 28);
    find_row(&screen, "Check delivery");
    let note = find_row(&screen, "Ask for the delivery receipt.").0;
    assert_eq!(find_row(&screen, "Correspondence").0, note + 1);

    // A full tree needs a spacer row. Keep the note visible if both dates
    // fit across the detail pane without shortening either date.
    for n in 3..=5 {
        let mut extra = serde_json::to_value(&app.state.todos[1]).unwrap();
        extra["key"] = json!(format!("PILOT-{n}"));
        app.state.todos.push(serde_json::from_value(extra).unwrap());
    }
    let tight = render_size(&app, 160, 27);
    assert_eq!(find_row(&tight, "Tasks  1/5").0, 7);
    let (_, dates) = find_row(&tight, "Deadline:");
    assert!(text(dates).contains("Scheduled: 2026-12-18T10:00:00 Europe/Berlin"));
    find_row(&tight, "Ask for the delivery receipt.");
}

#[test]
fn task_panes_have_a_divider_gaps_and_two_full_selection_bars() {
    let mut app = reader();
    app.mode(Mode::Task).unwrap();
    app.notice = "Test notice".into();
    for focus_mail in [false, true] {
        app.focus_mail = focus_mail;
        for monochrome in [false, true] {
            app.monochrome = monochrome;
            let screen = render(&app, 135);
            let rows: Vec<_> = screen.content().chunks(135).collect();
            let (bar, line) = find_row(&screen, "Correspondence  1/2");
            let divider = line.iter().position(|c| c.symbol() == "│").unwrap();
            let footer = find_row(&screen, "Test notice").0;
            let start = find_row(&screen, "Tasks  1/2").0 + 1;
            assert!(
                rows[start + 1..footer - 1]
                    .iter()
                    .all(|row| row[divider].symbol() == "│")
            );
            assert_eq!(rows[start][divider].symbol(), " ");
            assert_eq!(rows[footer - 1][divider].symbol(), " ");
            assert!(text(&rows[bar + 1][..divider]).trim().is_empty());
            assert!(text(&rows[bar + 2][..divider]).contains("Oak Studio"));
            assert!(text(&rows[bar + 3][..divider]).contains("Mira Klein"));
            assert!(text(&rows[bar + 4][..divider]).trim().is_empty());
            assert_eq!(footer, bar + 7);
            let task = find_row(&screen, "Plan delivery").1;
            let mail = &rows[bar + 2][..divider - 1];
            for (row, active) in [(task, !focus_mail), (mail, focus_mail)] {
                for cell in row {
                    assert!(!cell.modifier.contains(Modifier::UNDERLINED));
                    if monochrome {
                        assert!(cell.modifier.contains(Modifier::REVERSED));
                        assert_eq!(cell.modifier.contains(Modifier::DIM), !active);
                    } else if active {
                        assert_eq!(cell.bg, theme::FOCUS);
                    } else {
                        assert_eq!(cell.bg, theme::SOFT);
                        assert_eq!(cell.fg, theme::INK);
                    }
                }
            }
        }
    }
    // The title bars keep their short separator even in a single pane.
    assert!(
        !render(&app, 62).content()[62..31 * 62]
            .iter()
            .any(|c| c.symbol() == "│")
    );
}

#[test]
fn task_and_correspondence_have_independent_focus() {
    let mut app = reader();
    let key = |app: &mut App, key| {
        app.key(Path::new("."), KeyEvent::new(key, KeyModifiers::NONE))
            .unwrap()
    };
    key(&mut app, KeyCode::Char('t'));
    assert!(app.task_focus());
    assert_eq!(app.task, "PILOT-1");
    let wide = render(&app, 135);
    find_row(&wide, "Plan delivery");
    find_row(&wide, "Correspondence");
    find_row(&wide, "The desk is ready.");
    key(&mut app, KeyCode::Tab);
    assert!(!app.task_focus());
    assert_eq!(app.message().unwrap().mail.id, "first");
    find_row(&render(&app, 62), "The desk is ready.");
    key(&mut app, KeyCode::Esc);
    assert!(app.task_focus());
    key(&mut app, KeyCode::Char('m'));
    assert_eq!(app.mode, Mode::Mail);
    assert_eq!(app.selected, "first");
}

#[test]
fn task_correspondence_shows_outgoing_recipients_and_keeps_real_headers() {
    let mut app = reader();
    let outgoing = &mut app.state.messages[1];
    outgoing.route = "sent-copy".into();
    outgoing.mail.from = "Alex <alex@example.test>".into();
    outgoing.mail.to = "Mira <mira@example.test>".into();
    // A copy in the inbox may have an unread flag. It isn't new work.
    assert!(outgoing.unread());
    app.mode = Mode::Task;
    app.task = "PILOT-1".into();
    app.focus_mail = true;
    app.remember_linked("reply".into());
    app.body_id = "reply".into();
    app.body = "Friday works for me.".into();

    for width in [55, 106, 135, 190] {
        let screen = render(&app, width);
        let (bar, _) = find_row(&screen, "Correspondence  2/2");
        let (i, row) = find_row(&screen, "You → Mira");
        assert!(i > bar);
        assert!(text(row).split_once("You → Mira").unwrap().0.contains('→'));
        find_row(&screen, "Oak Studio");
        find_row(&screen, "Alex <alex@example.test>");
        find_row(&screen, "Mira <mira@example.test>");
        find_row(&screen, "Friday works for me.");
    }

    // At a width where the task list stays visible, only incoming mail
    // counts as new work, even if both rows have the same From address.
    let screen = render(&app, 135);
    assert!(!text(find_row(&screen, "Plan delivery").1).contains("1N"));
    app.state.messages[1].route = "thread".into();
    let screen = render(&app, 135);
    assert!(text(find_row(&screen, "Plan delivery").1).contains("1N"));
    let (bar, _) = find_row(&screen, "Correspondence  2/2");
    let mut rows = screen.content().chunks(135).skip(bar + 1).map(text);
    assert!(rows.any(|row| row.contains("Alex") && row.contains("Friday option")));
}

#[test]
fn inline_bars_start_at_the_current_choice_and_wait_for_confirmation() {
    use KeyCode::*;
    let mut app = reader();
    let press = |app: &mut App, key| {
        app.key(Path::new("."), KeyEvent::new(key, KeyModifiers::NONE))
            .unwrap()
    };
    let highlight = |cells: &[Cell]| -> String {
        cells
            .iter()
            .filter(|c| c.bg == theme::FOCUS)
            .map(Cell::symbol)
            .collect()
    };
    app.detail = true;
    app.scroll = 3;
    let original = render(&app, 135);
    let (top, header) = find_row(&original, "Contexts");
    let (bottom, footer) = find_row(&original, "Modes");
    assert_eq!((top, bottom), (0, 31));
    assert!(!text(header).contains("Mail") && !text(footer).contains("pilot"));
    press(&mut app, Char(' '));
    press(&mut app, Char('m'));
    assert_eq!(highlight(find_row(&render(&app, 135), "Modes").1), "[Mail]");
    press(&mut app, Char('j'));
    let picker = render(&app, 135);
    assert_eq!(highlight(find_row(&picker, "Modes").1).trim(), "Task");
    // Selecting in place leaves the reader rows untouched.
    assert_eq!(
        &picker.content()[..29 * 135],
        &original.content()[..29 * 135]
    );
    assert_eq!(app.mode, Mode::Mail);
    press(&mut app, Esc);
    assert!(app.bar_cursor.is_none() && app.detail && app.scroll == 3);
    assert_eq!(app.selected, "first");
    for key in [Char(' '), Char('m'), Right, Enter] {
        press(&mut app, key);
    }
    assert_eq!(app.mode, Mode::Task);
    assert_eq!(app.task, "PILOT-1");
    press(&mut app, Char(' '));
    press(&mut app, Char('c'));
    press(&mut app, Up);
    let picker = render(&app, 104);
    let (top, header) = find_row(&picker, "Contexts");
    assert_eq!(top, 0);
    assert_eq!(highlight(header).trim(), "bestellungen 0M 0T");
    assert!(text(header).contains("[pilot 0M 2T]"));
    press(&mut app, Esc);
    assert_eq!(app.context(), "pilot");
    for key in [Char(' '), Char('c'), Char('k'), Char('k'), Enter] {
        press(&mut app, key);
    }
    assert_eq!(app.context(), "personal");
    assert_eq!(app.mode, Mode::Task);
    assert!(app.todo().is_none());
    assert_eq!(find_row(&render(&app, 40), "personal").0, 0);
}

#[test]
fn overflowing_bars_follow_the_cursor_and_keep_the_shortcut_visible() {
    use KeyCode::*;
    use ratatui::style::Modifier;
    let mut app = reader();
    app.monochrome = true;
    for (key, active, left, right) in [
        (Char('c'), "pilot", false, true),
        (Char('j'), "studio", true, true),
        (Right, "personal", true, true),
        (Right, "bestellungen", true, false),
        (Char('j'), "pilot", false, true),
        (Char('m'), "Mail", true, true),
        (Char('k'), "Triage", false, true),
        (Left, "Session", true, false),
    ] {
        if matches!(key, Char('c' | 'm')) {
            app.key(Path::new("."), KeyEvent::new(Char(' '), KeyModifiers::NONE))
                .unwrap();
        }
        app.key(Path::new("."), KeyEvent::new(key, KeyModifiers::NONE))
            .unwrap();
        let screen = render(&app, 22);
        let line = if active.starts_with(char::is_lowercase) {
            0
        } else {
            31
        };
        let row = screen.content().chunks(22).nth(line).unwrap();
        let label = text(row);
        assert_eq!(label.contains('‹'), left, "{label}");
        assert_eq!(label.contains('›'), right, "{label}");
        let marked: String = row
            .iter()
            .filter(|cell| cell.modifier.contains(Modifier::UNDERLINED))
            .map(Cell::symbol)
            .collect();
        assert!(marked.contains(active), "{label:?} {marked:?}");
    }
    assert_eq!(app.mode, Mode::Mail);
    assert_eq!(app.context(), "pilot");
}

#[test]
fn workspace_does_not_duplicate_the_navigation_bars() {
    let mut app = reader();
    app.workspace = true;
    let screen = render(&app, 135);
    assert_eq!(find_row(&screen, "Oak Studio").0, 0);
    assert_eq!(find_row(&screen, "q quit").0, 31);
}

#[test]
fn narrow_task_footer_keeps_shortcuts_whole() {
    let mut app = reader();
    app.mode = Mode::Task;
    for width in [26, 77] {
        let screen = render(&app, width);
        assert!(
            text(find_row(&screen, "Tab mail").1)
                .trim_end()
                .ends_with("q quit")
        );
    }
}

#[test]
fn wrapped_summary_lines_align_while_the_message_starts_at_the_edge() {
    let mut app = reader();
    app.state.messages[0].mail.summary = format!("{}übermorgen.", "An offer ".repeat(7));
    let screen = render(&app, 168);
    let (start, label) = find_row(&screen, "Summary:");
    let (next, continuation) = find_row(&screen, "übermorgen.");
    assert_eq!(next, start + 1);
    assert!(text(label).starts_with("  Summary:   An offer"));
    assert!(text(continuation).starts_with("             übermorgen."));
    assert!(text(find_row(&screen, &app.body).1).starts_with(&app.body));
}

#[test]
fn triage_refresh_selects_the_next_surviving_message_in_display_order() {
    // The server returns archive order. Reviewed messages can still be in the
    // snapshot even after they leave this context's queue.
    fn snapshot(ids: &[i64]) -> Snapshot {
        let mut state = trial_reader().state;
        let template = json!(state.messages[0]);
        state.messages = ids
            .iter()
            .map(|&id| {
                let mut row: super::Message = serde_json::from_value(template.clone()).unwrap();
                row.mail.timestamp = id;
                row.mail.id = id.to_string();
                row.mail.fingerprint = id.to_string();
                row
            })
            .collect();
        state
    }

    for reader in [
        super::Reader::Builtin,
        super::Reader::NeoMutt,
        super::Reader::Comparison,
    ] {
        let mut app = App::new(snapshot(&[6, 5, 4, 3, 2, 1]));
        app.mode = Mode::Triage;
        app.reader = reader;
        app.selected = "3".into();
        for id in 1..=7 {
            app.live_bodies.insert(id.to_string(), format!("Body {id}"));
        }
        let mut refresh = |next, expected: &str| {
            app.replace_snapshot(next).unwrap();
            app.select(Path::new("/nonexistent-pilot"), 0);
            assert_eq!(app.selected, expected);
            assert_eq!(app.body_id, expected);
            assert_eq!(app.mode, Mode::Triage);
        };

        // A flag or note leaves the review open.
        let mut flags = snapshot(&[6, 5, 4, 3, 2, 1]);
        flags.messages[3].similar_ignored = true;
        refresh(flags, "3");
        let mut reviewed = snapshot(&[6, 5, 4, 3, 2, 1]);
        reviewed.messages[3].triage_contexts.clear();
        refresh(reviewed, "4");
        // A sender rule or task association can remove several rows at once.
        refresh(snapshot(&[7, 6, 2, 1]), "6");
        refresh(snapshot(&[7, 2, 1]), "7");
        // At the end, move up one instead of wrapping to the first message.
        refresh(snapshot(&[2, 1]), "2");
        refresh(snapshot(&[]), "");
    }
}

#[test]
fn live_triage_keeps_the_oldest_message_first_with_either_reader() {
    let mut app = reader();
    app.mode = Mode::Triage;
    app.state.page = Some(Default::default());
    app.state.messages[0].mail.timestamp += 60;
    for m in &mut app.state.messages {
        m.issue = None;
        m.mail.seen = false;
        m.resolve_triage(&app.state.policies);
    }
    for reader in [
        super::Reader::Builtin,
        super::Reader::NeoMutt,
        super::Reader::Comparison,
    ] {
        app.reader = reader;
        assert_eq!(app.messages()[0].mail.id, "reply");
    }
}

#[test]
fn a_filled_reader_keeps_a_blank_row_even_with_a_notice_and_at_eof() {
    for mode in [Mode::Triage, Mode::Mail, Mode::Task] {
        let mut app = vim_reader();
        app.mode = mode;
        if mode == Mode::Task {
            app.task = "PILOT-1".into();
            app.focus_mail = true;
            app.remember_linked("first".into());
        } else {
            app.state.messages[0].issue = None;
            app.state.messages[0].mail.seen = false;
            app.state.messages[0].resolve_triage(&app.state.policies);
        }
        app.state.status.live = Some(json!({"pending_flags": 1}));
        app.body = (0..100).map(|i| format!("Body line {i}\n")).collect();
        for (width, height, detail, workspace) in [
            (168, 40, false, true),
            (96, 28, false, false),
            (80, 16, true, true),
            (62, 14, true, false),
        ] {
            app.workspace = workspace;
            app.detail = detail;
            app.scroll = 0;
            let check = |screen: &Buffer, last: &str| {
                let info = find_row(screen, "1 IMAP").0;
                let mut rows = screen.content().chunks(usize::from(width));
                let previous = rows.nth(info - 2).unwrap();
                assert!(
                    text(previous).contains(last),
                    "{mode:?} {width} {height} {last}"
                );
                let gap = rows.next().unwrap();
                assert!(
                    gap.iter()
                        .all(|c| c.symbol() == " " && c.bg == theme::PAPER)
                );
            };
            let first = render_size(&app, width, height);
            if detail {
                type_vim(&mut app, "G");
                check(&render_size(&app, width, height), "Body line 99");
                type_vim(&mut app, "k");
                check(&render_size(&app, width, height), "Body line 98");
            } else {
                check(&first, "Body line");
            }
        }
    }
}

#[test]
fn linked_task_leaves_a_blank_line_above_the_mail_footer() {
    for (width, height, detail, last_line) in [
        (135, 32, false, "Deadline 2026-12-21"),
        (62, 14, true, "Plan delivery"),
    ] {
        let mut app = reader();
        app.detail = detail;
        app.notice = "Sync complete".into();
        if detail {
            app.begin("message-note Draft").unwrap();
        }
        let screen = render_size(&app, width, height);
        let last = find_row(&screen, last_line).0;
        let notice = find_row(&screen, "Sync complete").0;
        assert!(notice >= last + 2);
        let gap = screen
            .content()
            .chunks(usize::from(width))
            .nth(last + 1)
            .unwrap();
        assert!(text(gap).trim().is_empty());
        if detail {
            find_row(&screen, ": message-note Draft");
        }
    }
}

#[test]
fn task_mail_selection_survives_tab_task_context_and_mode_changes() {
    use KeyCode::*;
    let mut app = reader();
    app.mode = Mode::Task;
    // Use a file as the root so changing the selection never opens a real Maildir.
    let offline = tempfile::NamedTempFile::new().unwrap();
    let press = |app: &mut App, keys: &[KeyCode]| {
        for &key in keys {
            app.key(offline.path(), KeyEvent::new(key, KeyModifiers::NONE))
                .unwrap();
        }
    };
    app.select(offline.path(), 0);
    assert_eq!(app.linked(), "reply");
    press(&mut app, &[Tab, Char('k'), Tab, Char('j')]);
    assert_eq!(app.task, "PILOT-2");
    assert!(app.message().is_none());
    press(&mut app, &[Char('k')]);
    assert_eq!(app.linked(), "first");

    press(&mut app, &[Tab, Char(']'), Char('[')]);
    assert_eq!(app.linked(), "first");
    press(
        &mut app,
        &[Char(' '), Char('m'), Char('k'), Char('k'), Enter],
    );
    assert_eq!(app.mode, Mode::Triage);
    press(&mut app, &[Char('t')]);
    assert_eq!(app.linked(), "first");

    // An explicit jump from Mail still takes precedence.
    press(&mut app, &[Char('m'), Char('j'), Char('t')]);
    assert_eq!(app.linked(), "reply");
}

#[test]
fn task_mail_fallback_checks_membership_and_dates_across_threads() {
    let mut app = reader();
    let offline = tempfile::NamedTempFile::new().unwrap();
    app.mode = Mode::Task;
    app.state.messages[0].thread = "newer".into();
    app.state.messages[0].mail.timestamp += 60;
    app.select(offline.path(), 0);
    assert_eq!(app.linked(), "first");

    app.focus_mail = true;
    app.state.messages[1].mail.timestamp += 120;
    app.select(offline.path(), 0);
    assert_eq!(app.linked(), "first");
    app.state.messages[0].issue = Some("PILOT-2".into());
    app.select(offline.path(), 0);
    assert_eq!(app.linked(), "reply");
    assert!(app.focus_mail);
    app.state.messages[1].issue = None;
    app.select(offline.path(), 0);
    assert!(app.task_focus());
    assert!(app.message().is_none());
}
fn with_mail_count(count: usize) -> App {
    let mut app = reader();
    let mut template = serde_json::to_value(&app.state.messages[1]).unwrap();
    app.state.messages.clear();
    for i in 0..count {
        template["id"] = json!(format!("mail-{i}"));
        template["from"] = json!(format!("Sender {i}"));
        app.state
            .messages
            .push(serde_json::from_value(template.clone()).unwrap());
    }
    app
}

#[test]
fn full_mail_indexes_leave_the_last_line_blank_while_scrolling() {
    for mode in [Mode::Triage, Mode::Mail] {
        let mut app = with_mail_count(30);
        app.mode = mode;
        for message in &mut app.state.messages {
            message.issue = None;
            message.resolve_triage(&app.state.policies);
        }
        for width in [62, 135] {
            for i in [0, 9, 29] {
                app.selected = format!("mail-{i}");
                let screen = render(&app, width);
                let (bar, _) = find_row(&screen, &format!("  {}/30", i + 1));
                let gap = screen
                    .content()
                    .chunks(width as usize)
                    .nth(bar - 1)
                    .unwrap();
                assert!(text(gap).trim().is_empty());
                let (n, current) = find_row(&screen, &format!("Sender {i} "));
                assert!(n < bar - 1 && current.iter().all(|cell| cell.bg == theme::FOCUS));
            }
        }
    }
}

#[test]
fn correspondence_window_depends_on_count_and_keeps_the_selection_visible() {
    for count in [0, 1, 3, 4, 5, 8, 12] {
        let mut app = with_mail_count(count);
        app.mode = Mode::Task;
        app.task = "PILOT-1".into();
        app.focus_mail = count > 0;
        app.notice = "Footer notice".into();
        for (height, max_rows) in [(23, 4), (32, 8), (45, 8)] {
            let expected = count.clamp(4, max_rows);
            for i in 0..count.max(1) {
                if count > 0 {
                    app.remember_linked(format!("mail-{i}"));
                }
                let screen = render_size(&app, 135, height);
                let (bar, _) = find_row(&screen, "Correspondence");
                let (footer, _) = find_row(&screen, "Footer notice");
                assert_eq!(footer - bar, expected + 3);
                if count > 0 {
                    let mut visible = screen.content().chunks(135).skip(bar + 2).take(expected);
                    let row = visible.find(|row| row[0].bg == theme::FOCUS).unwrap();
                    assert!(text(&row[..60]).contains(&format!("Sender {i} ")));
                }
            }
        }
    }
}

#[test]
fn project_headings_are_skipped_and_dates_align_across_the_tree() {
    let mut app = reader();
    let mut template = serde_json::to_value(&app.state.todos[0]).unwrap();
    app.state.todos.clear();
    for (n, project, parent, due, scheduled) in [
        (1, Some("Press"), None, true, true),
        (2, Some("Press"), Some("PILOT-1"), false, true),
        (3, Some("Press"), Some("PILOT-1"), true, false),
        (4, Some("Gallery"), None, true, false),
        (5, Some("Press"), None, false, false),
        (6, None, None, false, false),
    ] {
        template["key"] = json!(format!("PILOT-{n}"));
        template["title"] = json!(format!("Title {n}"));
        template["project"] = json!(project);
        template["parent"] = json!(parent);
        template["deadline"] = json!(due.then_some("2026-12-21"));
        template["scheduled"] = json!(scheduled.then_some("2026-12-18T10:00:00"));
        app.state
            .todos
            .push(serde_json::from_value(template.clone()).unwrap());
    }
    app.mode(Mode::Task).unwrap();
    let tall = render_size(&app, 135, 44);
    assert_eq!(find_row(&tall, "Press").0, 2);
    let lines: Vec<_> = tall.content().chunks(135).skip(1).map(text).collect();
    assert!(lines[2].contains("├─") && lines[3].contains("│ ├─") && lines[4].contains("│ └─"));
    assert!(lines[5].contains("Title 5"));
    assert!(lines[6].contains("Gallery") && lines[7].contains("Title 4"));
    assert!(lines[8].contains("No project") && lines[9].contains("Title 6"));
    assert!(lines[10].trim().is_empty());
    assert!(lines[11].contains("Tasks  1/6"));
    let pos = |i: usize, s: &str| lines[i].split_once(s).unwrap().0.width();
    assert_eq!(pos(2, "Scheduled"), pos(3, "Scheduled"));
    assert_eq!(pos(2, "Deadline"), pos(4, "Deadline"));
    assert_eq!(pos(2, "Deadline"), pos(7, "Deadline"));
    assert_eq!(pos(2, "Title"), pos(3, "Title"));
    assert!(!lines[3].contains("Deadline") && !lines[4].contains("Scheduled"));
    let offline = tempfile::NamedTempFile::new().unwrap();
    for (i, key) in [1, 2, 3, 5, 4, 6].into_iter().enumerate() {
        assert_eq!(app.task, format!("PILOT-{key}"));
        let group = app
            .todo()
            .unwrap()
            .project
            .as_deref()
            .unwrap_or("No project");
        for width in [62, 135] {
            let screen = render_size(&app, width, 24);
            let (bar, _) = find_row(&screen, &format!("Tasks  {}/6", i + 1));
            let (row, selected) = find_row(&screen, &format!("Title {key}"));
            let gap = screen
                .content()
                .chunks(usize::from(width))
                .nth(bar - 1)
                .unwrap();
            assert!(
                gap.iter()
                    .all(|c| c.symbol() == " " && c.bg == theme::PAPER)
            );
            assert!(find_row(&screen, group).0 < row && row < bar - 1);
            assert!(selected.iter().all(|c| c.bg == theme::FOCUS));
        }
        app.select(offline.path(), 1);
    }
}
fn vim_reader() -> App {
    let mut app = reader();
    app.vim = true;
    app
}

#[test]
fn imap_exceptions_use_a_quiet_indicator_without_replacing_other_notices() {
    let mut app = vim_reader();
    assert!(!app.completions().contains(&"sync"));
    app.state.status.live = Some(json!({
        "blocked_flags":2,"pending_flags":0,"failed_flags":0
    }));
    for mode in [
        Mode::Triage,
        Mode::Mail,
        Mode::Task,
        Mode::Briefing,
        Mode::Calendar,
    ] {
        app.mode = mode;
        assert!(app.completions().contains(&"sync"));
        let screen = render(&app, 95);
        let (_, row) = find_row(&screen, "IMAP · 2 skipped   :sync");
        assert_color(row, "IMAP · 2 skipped   :sync", theme::QUIET);
        assert_eq!(
            screen
                .content()
                .chunks(95)
                .filter(|r| text(r).contains("IMAP"))
                .count(),
            1
        );
    }
    app.notice = "Applied changes".into();
    let screen = render(&app, 38);
    let (_, row) = find_row(&screen, "Applied changes");
    assert!(text(row).contains(":sync"));
    app.notice.clear();
    app.state.status.problem = Some("Mailbox worker offline".into());
    let screen = render(&app, 38);
    let (_, row) = find_row(&screen, "Mailbox worker offline");
    assert_color(row, "Mailbox worker offline", theme::ERROR);
    app.state.status.problem = None;
    app.state.status.live = Some(json!({"blocked_flags":0,"pending_flags":0}));
    assert!(app.sync_indicator(80).is_none());
    app.state.status.live = Some(json!({"blocked_flags":1,"pending_flags":5,"failed_flags":3}));
    assert_eq!(
        app.sync_indicator(80).unwrap(),
        "IMAP · 2 queued · 3 retrying · 1 skipped   :sync"
    );
    assert_eq!(app.sync_indicator(20).unwrap(), "IMAP 6  :sync");
    assert_eq!(app.sync_indicator(8).unwrap(), ":sync");
}

fn press_vim(app: &mut App, key: KeyCode, modifiers: KeyModifiers) -> bool {
    app.key(
        Path::new("/nonexistent-pilot"),
        KeyEvent::new(key, modifiers),
    )
    .unwrap()
}

fn type_vim(app: &mut App, keys: &str) {
    for ch in keys.chars() {
        let code = match ch {
            '\n' => KeyCode::Enter,
            '\x1b' => KeyCode::Esc,
            '\t' => KeyCode::Tab,
            _ => KeyCode::Char(ch),
        };
        assert!(!press_vim(app, code, KeyModifiers::NONE));
    }
}

#[test]
fn vim_task_navigation_tracks_focus_and_restores_correspondence() {
    let mut app = vim_reader();
    type_vim(&mut app, " mta\t\n");
    assert_eq!(app.mode, Mode::Task);
    assert_eq!(app.linked(), "first");
    type_vim(&mut app, "ll");
    assert!(app.detail && app.focus_mail);
    type_vim(&mut app, "j");
    assert_eq!(app.linked(), "first");
    type_vim(&mut app, "J");
    assert_eq!(app.linked(), "reply");
    type_vim(&mut app, "h");
    assert!(app.focus_mail && !app.detail);
    type_vim(&mut app, "hjl");
    assert_eq!(app.task, "PILOT-2");
    assert!(app.detail && app.task_focus());
    type_vim(&mut app, "hk");
    assert_eq!(app.linked(), "reply");
    type_vim(&mut app, "l/oak\n");
    assert_eq!(app.linked(), "first");
    type_vim(&mut app, "h/receipt\n");
    assert_eq!(app.task, "PILOT-2");
    type_vim(&mut app, "/pilot\nn");
    assert_eq!(app.task, "PILOT-2");
    type_vim(&mut app, "N");
    assert_eq!(app.task, "PILOT-1");
    type_vim(&mut app, " cst\t\n");
    assert_eq!(app.context(), "studio");
}

#[test]
fn vim_counts_half_pages_and_detail_find_use_the_visible_pane() {
    let mut app = vim_reader();
    app.body = (0..100).map(|i| format!("Sample line {i}\n")).collect();
    type_vim(&mut app, "l");
    render(&app, 120);
    type_vim(&mut app, "5j");
    assert_eq!(app.scroll, 5);
    assert!(!press_vim(
        &mut app,
        KeyCode::Char('d'),
        KeyModifiers::CONTROL
    ));
    // Keep a gap both above the linked task and above the footer.
    assert_eq!(app.scroll, 5 + 20 / 2);
    assert!(!press_vim(
        &mut app,
        KeyCode::Char('u'),
        KeyModifiers::CONTROL
    ));
    assert_eq!(app.scroll, 5);
    type_vim(&mut app, "G");
    find_row(&render(&app, 120), "Sample line 99");
    let end = app.scroll;
    type_vim(&mut app, "jk");
    assert_eq!(app.scroll, end - 1);
    type_vim(&mut app, "gg");
    assert_eq!(app.scroll, 0);
    type_vim(&mut app, "/LINE 9\nn");
    let screen = render(&app, 120);
    let (_, row) = find_row(&screen, "Sample line 90");
    assert!(
        row.iter()
            .any(|cell| cell.modifier.contains(Modifier::REVERSED))
    );
    type_vim(&mut app, "N");
    find_row(&render(&app, 120), "Sample line 9 ");
    type_vim(&mut app, "h2G");
    assert_eq!(app.selected, "reply");
    type_vim(&mut app, "gg");
    assert_eq!(app.selected, "first");
}

#[test]
fn vim_commands_do_not_leak_into_editors_or_selectors() {
    let mut app = vim_reader();
    type_vim(&mut app, "i:q gg zx m");
    find_row(&render(&app, 120), ": message-note :q gg zx m");
    assert!(!press_vim(
        &mut app,
        KeyCode::Char('c'),
        KeyModifiers::CONTROL
    ));
    assert!(app.input.is_none());
    type_vim(&mut app, " c\x1b5g\x1bj");
    assert_eq!(app.selected, "reply");
    type_vim(&mut app, "t");
    assert!(!press_vim(
        &mut app,
        KeyCode::Char('x'),
        KeyModifiers::CONTROL
    ));
    assert!(app.input.is_none());
    type_vim(&mut app, "oAnother task");
    find_row(&render(&app, 120), ": new-task Another task");
    type_vim(&mut app, "\x1b ?G");
    assert!(app.preview.is_some());
    type_vim(&mut app, "q");
    assert!(app.preview.is_none());
    type_vim(&mut app, "q");
    assert_eq!(app.mode, Mode::Triage);
    assert!(app.message().is_none());
    app.disconnected = true;
    type_vim(&mut app, "?:q");
    assert!(press_vim(&mut app, KeyCode::Enter, KeyModifiers::NONE));
}

#[test]
fn vim_task_search_opens_a_matching_fold_and_skips_unrelated_projects() {
    let mut app = vim_reader();
    app.state.todos[0].project = Some("Furniture".into());
    app.state.todos[1].project = Some("Documents".into());
    type_vim(&mut app, "tzM");
    assert!(app.folded_project().is_some());
    type_vim(&mut app, "/copy\n");
    assert_eq!(app.task, "PILOT-2");
    type_vim(&mut app, "k");
    assert!(app.folded_project().unwrap().contains("Furniture"));
    type_vim(&mut app, "l");
    assert_eq!(app.task, "PILOT-1");
    type_vim(&mut app, "za");
    assert!(app.folded_project().is_some());
    type_vim(&mut app, "zRG");
    assert_eq!(app.task, "PILOT-2");
    type_vim(&mut app, "zMml");
    assert!(app.detail && app.mode == Mode::Mail);
    type_vim(&mut app, "J");
    assert!(app.detail);
}
#[test]
fn vim_detail_search_visits_each_match_without_splitting_unicode() {
    let mut app = vim_reader();
    app.body = "İstanbul ist das Ziel. Das ist klar.".into();
    type_vim(&mut app, "l");
    render(&app, 120);
    type_vim(&mut app, "/ist\n");
    for expected in [9, 27, 9] {
        let screen = render(&app, 120);
        let (_, row) = find_row(&screen, "İstanbul");
        let matches: Vec<_> = row
            .iter()
            .enumerate()
            .filter_map(|(i, cell)| cell.modifier.contains(Modifier::REVERSED).then_some(i))
            .collect();
        let x = text(row).find("İstanbul").unwrap() + expected;
        assert_eq!(matches, [x, x + 1, x + 2]);
        type_vim(&mut app, "n");
    }
}
#[test]
fn workspace_triage_offers_primary_actions_and_reply_stays_in_the_editor() {
    let mut app = vim_reader();
    app.workspace = true;
    type_vim(&mut app, "AR");
    assert!(app.input.is_none());
    app.mode = Mode::Triage;
    app.state.messages[0].issue = None;
    app.state.messages[0].mail.seen = false;
    app.state.messages[0].resolve_triage(&app.state.policies);
    let screen = render(&app, 120);
    let (_, strip) = find_row(
        &screen,
        "A Acknowledge   R Reply   x Ignore   : Action   ? More",
    );
    assert!(strip.iter().all(|c| c.bg == theme::STRIP));
    assert_color(strip, "R", theme::KEY);
    assert_color(strip, "Reply", theme::SHORTCUT);
    let (_, body) = find_row(&screen, &app.body);
    assert!(body.iter().all(|c| c.bg == theme::PAPER));
    type_vim(&mut app, "RAsk about April");
    find_row(&render(&app, 120), ": needs-reply Ask about April");
    type_vim(&mut app, "\x1b?");
    let screen = render(&app, 120);
    find_row(&screen, "Ctrl-w g Go to");
    find_row(&screen, ":needs-reply");
    assert!(app.input.is_none());
    assert!(!app.state.messages[0].mail.seen);
}

#[test]
fn vim_narrow_footer_keeps_help_and_exit_visible() {
    let mut app = vim_reader();
    type_vim(&mut app, "t");
    let screen = render(&app, 40);
    let (_, row) = find_row(&screen, "? help   :q quit");
    assert_eq!(text(row).trim_end(), "l open   za fold   ? help   :q quit");
    type_vim(&mut app, " ");
    let screen = render(&app, 40);
    let (_, row) = find_row(&screen, "c Context   m Mode");
    assert!(text(row).trim_end().ends_with("u Update preview"));
}

fn with_draft() -> App {
    let mut app = reader();
    let mut row = serde_json::to_value(&app.state.messages[1]).unwrap();
    let id = uuid::Uuid::new_v4();
    row["id"] = json!(format!("<reply:{id}>"));
    row["from"] = json!("alex@example.test");
    row["to"] = json!("mira@example.test");
    row["subject"] = json!("Re: Friday option");
    row["revision"] = json!(5);
    row["reply"] = json!({
        "id": id, "source": "reply", "state":"ready",
        "senders":["alex@example.test","other@example.test"],
        "body":"Hi Mira,\n\nFriday works.\nAlex"
    });
    let draft = serde_json::from_value(row).unwrap();
    app.state.messages.push(draft);
    app.state.page = Some(Default::default());
    app.state.page.as_mut().unwrap().ids = app
        .state
        .messages
        .iter()
        .map(|m| m.mail.id.clone())
        .collect();
    app.mode = Mode::Task;
    app.select(Path::new("/nonexistent-pilot"), 0);
    app.focus_mail = true;
    app
}

#[test]
fn overlapping_draft_edits_show_both_copies_without_rebasing_the_approval() {
    let app = with_draft();
    let message = &app.state.messages[2];
    let reply = message.reply.as_ref().unwrap();
    let request_id = uuid::Uuid::new_v4();
    let edit = reply.edit(message, request_id, "edit", Some("Monday locally".into()));
    let mut saved: Message =
        serde_json::from_value(serde_json::to_value(message).unwrap()).unwrap();
    saved.revision += 1;
    saved.reply.as_mut().unwrap().body = "Tuesday elsewhere".into();
    let comparison = |newer: &Message| {
        edit.review_lines(message, reply, Some(newer))
            .into_iter()
            .map(|line| line.to_string())
            .collect::<Vec<_>>()
            .join("\n")
    };
    let text = comparison(&saved);
    for label in [
        "Your local edit",
        "Monday locally",
        "Current saved version",
        "Tuesday elsewhere",
    ] {
        assert!(text.contains(label), "{label} missing from {text}");
    }
    assert_eq!(edit.request_id, request_id);
    assert!(edit.matches_draft(message, reply));
    assert!(!edit.matches_draft(&saved, saved.reply.as_ref().unwrap()));
    saved.reply.as_mut().unwrap().id = uuid::Uuid::new_v4();
    assert!(!comparison(&saved).contains("Tuesday elsewhere"));
}

#[test]
fn virtual_reply_stays_in_task_and_tracks_a_new_revision_without_fetching_mail() {
    let mut app = with_draft();
    assert_eq!(app.messages().len(), 3);
    assert!(app.body.is_empty());
    assert!(app.live_bodies.is_empty());
    let screen = render(&app, 138);
    for value in [
        "Draft →",
        "Draft · not sent",
        "mira@example.test",
        "Friday works.",
        ":send-draft",
        ":draft-cc",
    ] {
        find_row(&screen, value);
    }
    app.state.messages[2].reply.as_mut().unwrap().body = "Saturday instead.".into();
    app.state.messages[2].revision += 1;
    app.select(Path::new("/nonexistent-pilot"), 0);
    find_row(&render(&app, 76), "Saturday instead.");
    assert!(!app.completions().contains(&"message-note"));
    assert!(!app.completions().contains(&"unlink-task"));
    app.mode(Mode::Mail).unwrap();
    assert_eq!(app.selected, "reply");
    assert_eq!(app.messages().len(), 2);
    assert!(app.messages().iter().all(|m| m.reply.is_none()));
}

#[test]
fn original_draft_can_be_the_only_correspondence_and_is_reassignable_until_sent() {
    let mut app = with_draft();
    app.state.messages.retain(|m| m.reply.is_some());
    app.state.messages[0].reply.as_mut().unwrap().source.clear();
    assert_eq!(app.messages().len(), 1);
    let screen = render(&app, 138);
    find_row(&screen, "Draft → mira");
    find_row(&screen, "Draft · not sent");
    find_row(&screen, "Friday works.");
    for action in ["reassign-task", "unlink-task", "edit-draft", "send-draft"] {
        assert!(app.completions().contains(&action));
    }
    app.state.messages[0].reply.as_mut().unwrap().state = "queued".into();
    assert!(!app.completions().contains(&"reassign-task"));
    assert!(!app.completions().contains(&"unlink-task"));
}

#[test]
fn sent_replies_and_originals_show_the_recipient_and_delivery_state() {
    for (source, label) in [("reply", "Sent reply"), ("", "Sent message")] {
        let mut app = with_draft();
        let row = &mut app.state.messages[2];
        let reply = row.reply.as_mut().unwrap();
        reply.state = "sent".into();
        reply.source = source.into();
        let screen = render(&app, 138);
        find_row(&screen, "Sent → mira");
        find_row(&screen, label);
        find_row(&screen, "mira@example.test");
        find_row(&screen, "Friday works.");
        assert!(!app.completions().contains(&"send-draft"));
    }
}

#[test]
fn draft_commands_guard_send_discard_and_edit_the_selected_revision() {
    let dir = Path::new("/nonexistent-pilot");
    for vim in [false, true] {
        let mut app = with_draft();
        app.vim = vim;
        for action in ["send", "discard"] {
            app.begin(&format!("{action}-draft")).unwrap();
            app.submit(dir).unwrap();
            let pending = app.pending_draft().unwrap();
            assert_eq!(pending.id, app.focused_reply().unwrap().id);
            assert_eq!(pending.action, action);
            assert_eq!(pending.revision, 5);
            let screen = render(&app, 72);
            for text in [
                "alex@example.test",
                "mira@example.test",
                "Re: Friday option",
                "Friday works.",
                "Esc cancel",
            ] {
                find_row(&screen, text);
            }
            app.key(dir, KeyCode::Enter.into()).unwrap();
            assert!(!app.input.as_ref().unwrap().submitted);
            app.key(dir, KeyCode::Esc.into()).unwrap();
            assert!(app.pending_draft().is_none());
        }
        app.key(dir, KeyCode::Char(if vim { 'i' } else { 'e' }).into())
            .unwrap();
        assert_eq!(app.pending_draft().unwrap().action, "edit");
        app.key(dir, KeyCode::Esc.into()).unwrap();
        app.begin("send-draft").unwrap();
        app.submit(dir).unwrap();
        app.state.messages[2].revision += 1;
        let err = app.key(dir, KeyCode::Char('y').into()).unwrap_err();
        assert!(err.to_string().contains("Draft changed"));
        assert!(!app.input.as_ref().unwrap().submitted);
    }
}

#[test]
fn copied_recipients_must_be_visible_for_task_approval() {
    let dir = Path::new("/nonexistent-pilot");
    let mut app = with_draft();
    assert!(app.completions().contains(&"draft-cc"));
    let cc: Vec<String> = (0..20)
        .map(|i| format!("long-name-{i}@department.example.test"))
        .collect();
    app.state.messages[2].mail.cc = cc.join(", ");
    app.begin("send-draft").unwrap();
    app.submit(dir).unwrap();
    assert_eq!(app.pending_draft().unwrap().cc.as_ref(), Some(&cc));
    let screen = render_size(&app, 72, 14);
    find_row(&screen, &cc[0]);
    find_row(&screen, "PgDn review Cc");
    let err = app.key(dir, KeyCode::Char('y').into()).unwrap_err();
    assert!(err.to_string().contains("review all Cc"));
    assert!(!app.input.as_ref().unwrap().submitted);
    for _ in 0..3 {
        app.key(dir, KeyCode::PageDown.into()).unwrap();
        render_size(&app, 72, 14);
    }
    let screen = render_size(&app, 72, 14);
    find_row(&screen, &cc[19]);
    find_row(&screen, "y send now");
}

#[test]
fn task_requires_review_of_automatic_bcc_even_without_cc() {
    let dir = Path::new("/nonexistent-pilot");
    let mut app = with_draft();
    let address = "archive@example.test";
    let row = &mut app.state.messages[2];
    row.reply.as_mut().unwrap().bcc = Some(address.into());
    let preview = render(&app, 138);
    find_row(&preview, "Auto Bcc:");
    find_row(&preview, address);

    // Enough wraps above Bcc to put it on the second screen.
    app.state.messages[2].mail.to = format!("{}@{}.example.test", "a".repeat(56), "b".repeat(52));
    app.begin("send-draft").unwrap();
    app.submit(dir).unwrap();
    let edit = app.pending_draft().unwrap();
    assert_eq!(edit.bcc.as_deref(), Some(address));
    assert!(edit.cc.is_none());
    find_row(&render_size(&app, 40, 9), "PgDn review Bcc");
    let error = app.key(dir, KeyCode::Char('y').into()).unwrap_err();
    assert!(error.to_string().contains("including Bcc"));
    assert!(!app.input.as_ref().unwrap().submitted);
    app.key(dir, KeyCode::PageDown.into()).unwrap();
    let screen = render_size(&app, 40, 9);
    find_row(&screen, address);
    find_row(&screen, "y send now");

    // A changed account policy can affect copies independently of the body.
    app.state.messages[2].reply.as_mut().unwrap().bcc = Some("different@example.test".into());
    let error = app.key(dir, KeyCode::Char('y').into()).unwrap_err();
    assert!(error.to_string().contains("Draft changed"));
    app.key(dir, KeyCode::Esc.into()).unwrap();
    app.begin("discard-draft").unwrap();
    app.submit(dir).unwrap();
    assert!(app.pending_draft().unwrap().bcc.is_none());
}

#[test]
fn draft_sender_picker_and_state_restrict_available_actions() {
    let mut app = with_draft();
    let dir = Path::new("/nonexistent-pilot");
    app.state.messages[2].mail.from.clear();
    assert!(!app.completions().contains(&"send-draft"));
    app.begin("draft-from").unwrap();
    app.submit(dir).unwrap();
    let screen = render(&app, 72);
    find_row(&screen, "other@example.test");
    app.key(dir, KeyCode::Esc.into()).unwrap();
    app.begin("draft-from invalid@example.test").unwrap();
    assert!(app.submit(dir).is_err());
    assert!(app.pending_draft().is_none());
    app.key(dir, KeyCode::Esc.into()).unwrap();
    for (state, actions) in [
        ("pending", vec!["discard-draft"]),
        ("failed", vec!["retry-draft", "discard-draft"]),
        ("sending", vec![]),
        ("queued", vec![]),
        ("unknown", vec![]),
        ("sent", vec![]),
    ] {
        app.state.messages[2].reply.as_mut().unwrap().state = state.into();
        assert_eq!(app.completions(), [actions, vec!["config"]].concat());
    }
}
