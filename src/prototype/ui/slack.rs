//! A row represents one Slack thread, or one standalone message. All posts
//! are presented together so a reply can be understood in context.
use super::super::SlackThread;
use super::*;

impl App {
    // When the list carries only metadata, load the selected revision. A
    // concurrent edit withdraws that revision instead of mixing two versions.
    pub(super) fn load_slack_posts(&mut self, dir: &Path) {
        let Some(m) = self.message().filter(|m| {
            !m.ignored
                && m.slack
                    .as_ref()
                    .is_some_and(|slack| slack.post_count != 0 && slack.posts.is_empty())
        }) else {
            return;
        };
        let id = m.mail.id.clone();
        let request = Request::SlackPosts {
            id: id.clone(),
            revision: m.revision,
        };
        if let Ok(value) = call(dir, request)
            && let Ok(posts) = serde_json::from_value(value)
            && let Some(thread) = self
                .state
                .messages
                .iter_mut()
                .find(|m| m.mail.id == id)
                .and_then(|m| m.slack.as_mut())
        {
            thread.posts = posts;
        }
    }
}

impl SlackThread {
    pub(super) fn label(&self) -> String {
        format!("Slack {}", clean(&self.conversation))
    }

    pub(super) fn matches(&self, query: &str) -> bool {
        [&self.workspace, &self.conversation, &self.reason]
            .into_iter()
            .chain(self.posts.iter().flat_map(|p| [&p.author, &p.text]))
            .any(|value| value.to_lowercase().contains(query))
    }

    pub(super) fn lines(
        &self,
        row: &Message,
        compact: bool,
        width: usize,
        archive: bool,
    ) -> Vec<Line<'static>> {
        let mut heading = Line::from(vec![
            "Slack  ".fg(theme::LABEL).bold(),
            clean(&self.workspace).fg(theme::QUIET),
            "  ·  ".fg(theme::RULE),
            clean(&self.conversation).fg(theme::KEY).bold(),
        ]);
        if self.conversation != "DM" {
            heading.push_span("  ·  ".fg(theme::RULE));
            heading.push_span(clean(&self.reason).fg(theme::INK));
        }
        let day = index::date(&row.mail.date, false);
        if heading.width() + day.width() + 4 <= width {
            heading.push_span(format!("    {day}").fg(theme::QUIET));
        }
        let mut lines = vec![heading];
        if row.ignored {
            lines.push("Ignored conversation".into());
            return lines;
        }
        if archive {
            lines.push(header("Context", &row.contexts.join(", ")));
        }
        if let Some(reason) = row.exclusion_note() {
            lines.push(header("Policy", &reason));
        }
        if let Some(note) = &row.note {
            lines.push(header("Your note", note));
        }
        if self.posts.is_empty() {
            lines.push(
                "Slack thread unavailable · r refresh"
                    .fg(theme::ERROR)
                    .into(),
            );
            return lines;
        }
        let earlier = if compact {
            self.posts.len().saturating_sub(1)
        } else {
            0
        };
        if earlier > 0 {
            lines.push(
                format!("{earlier} earlier · l to expand")
                    .fg(theme::QUIET)
                    .into(),
            );
        } else {
            lines.push(Line::from("─".repeat(width)).fg(theme::RULE));
        }
        for (i, post) in self.posts.iter().skip(earlier).enumerate() {
            if i > 0 {
                lines.push(Line::default());
            }
            let author = if post.own {
                "You".fg(theme::REQUEST)
            } else {
                clean(&post.author).fg(theme::LABEL)
            };
            lines.push(Line::from(vec![
                author.bold(),
                format!("  {}", clean(&post.time)).fg(theme::QUIET),
            ]));
            lines.extend(body::lines(&post.text));
        }
        lines
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn preview() -> App {
        let mut app = display_tests::reader();
        app.mode = Mode::Triage;
        app.state.slack_preview = true;
        app.state.page = Some(Default::default());
        app.state.status.live = Some(json!({"similarity":{"enabled":true}}));
        for row in &mut app.state.messages {
            row.issue = None;
            row.mail.seen = false;
            row.mail.from = "List <list@example.test>".into();
            row.resolve_triage(&app.state.policies);
        }
        let row = &mut app.state.messages[0];
        row.thread = "slack-thread".into();
        row.mail.subject = "Spare key?".into();
        row.slack = Some(serde_json::from_value(json!({
            "workspace": "Studio", "conversation": "#room", "reason": "Thread reply",
            "posts": [
                {"own": true, "author": "Alex", "time": "08:40", "text": "Remember the chairs"},
                {"own": false, "author": "Pat", "time": "09:00", "text": "Spare key?\u{001b}[2J"},
            ]
        })).unwrap());
        app
    }

    #[test]
    fn small_preview_shows_latest_and_expands_to_searchable_transcript() {
        let mut app = preview();
        let compact = display_tests::render_size(&app, 58, 24);
        let text = compact
            .content()
            .iter()
            .map(|c| c.symbol())
            .collect::<String>();
        assert!(text.contains("#room  Spare key?") && text.contains("1 earlier"));
        assert!(!text.contains("Remember the chairs") && !text.contains("U Links"));
        let search = Search {
            text: "CHAIRS".into(),
            ..Default::default()
        };
        assert!(search.matches(app.message().unwrap()));
        app.detail = true;
        let lines = app.message_lines(false, 58);
        assert!(
            lines
                .iter()
                .any(|l| l.to_string().contains("Remember the chairs"))
        );
        assert!(
            lines
                .iter()
                .all(|l| !l.to_string().contains(char::is_control))
        );
        app.state.messages[0].ignored = true;
        assert!(!search.matches(app.message().unwrap()));
        assert!(
            app.message_lines(false, 58)
                .iter()
                .all(|l| !l.to_string().contains("key"))
        );
    }

    #[test]
    fn task_correspondence_keeps_own_posts_in_the_linked_slack_thread() {
        let mut app = preview();
        app.mode = Mode::Task;
        app.task = "PILOT-1".into();
        app.state.messages[0].issue = Some(app.task.clone());
        app.focus_mail = true;
        app.remember_linked("first".into());
        for width in [62, 135] {
            let screen = display_tests::render_size(&app, width, 32);
            let text: String = screen.content().iter().map(|c| c.symbol()).collect();
            assert!(text.contains("Correspondence  1/1"));
            assert!(text.contains("You  08:40") && text.contains("Remember the chairs"));
            assert!(text.contains("Pat  09:00") && text.contains("Spare key?"));
        }
    }

    #[test]
    fn only_mail_can_move_to_the_invoice_ledger_and_external_sources_have_no_sender_rules() {
        let dir = Path::new("/nonexistent-pilot");
        for imap in [false, true] {
            let mut app = preview();
            app.state.slack_preview = false;
            if imap {
                app.state.messages[0].slack = None;
                app.state.messages[0].mail.id = "imap:example".into();
                app.selected = "imap:example".into();
            }
            assert!(!app.completions().contains(&"ignore-sender"));
            assert!(!app.completions().contains(&"ignore-similar"));
            assert!(app.key(dir, Key::Char('X').into()).is_err());
            assert!(
                app.stage(dir, Uuid::new_v4(), "wrong-context bestellungen")
                    .is_err()
            );
            assert!(!app.valid_destination(app.message().unwrap(), "bestellungen"));
            let invoices = crate::prototype::policy::starter()
                .unwrap()
                .into_iter()
                .find(|p| p.name == crate::prototype::FINANCE)
                .unwrap();
            app.state.policies.push(invoices);
            assert_eq!(
                app.valid_destination(app.message().unwrap(), crate::prototype::FINANCE),
                imap
            );
            assert_eq!(app.triage_count(), 0);
            app.stage(dir, Uuid::new_v4(), "needs-reply instructions")
                .unwrap();
            app.review_triage(triage::Scope::All).unwrap();
            let Some(triage::Dialog::Apply { lines, .. }) = &app.triage.dialog else {
                panic!()
            };
            assert!(
                lines
                    .iter()
                    .any(|line| line.to_string().contains("task only"))
            );
        }
    }

    #[test]
    fn slack_names_do_not_trigger_mail_rules_or_neomutt() {
        let mut app = preview();
        app.reader = Reader::NeoMutt;
        assert!(!app.native_mail());
        assert!(!app.completions().contains(&"ignore-sender"));
        assert!(!app.completions().contains(&"ignore-similar"));
        let dir = Path::new("/nonexistent-pilot");
        app.key(dir, Key::Char('A').into()).unwrap();
        assert_eq!(app.selected, "reply");
        assert!(!app.native_mail());
        assert!(app.completions().contains(&"ignore-sender"));
        app.key(dir, Key::Char('X').into()).unwrap();
        app.review_triage(triage::Scope::All).unwrap();
        let Some(triage::Dialog::Apply { choices, .. }) = &app.triage.dialog else {
            panic!()
        };
        assert_eq!(choices.len(), 2);
    }
}
