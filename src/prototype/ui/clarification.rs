//! Task and Briefing share the same review. Reading a suggestion never resolves it.
use super::*;
use anyhow::Context;

impl Todo {
    pub(super) fn clarification_badge(&self, width: usize) -> &'static str {
        if width >= 40 && self.sync_reviews.iter().any(|r| r.kind == "conflict") {
            "! Sync conflict · "
        } else if (self.clarification.is_none() && self.sync_reviews.is_empty()) || width == 0 {
            ""
        } else if width >= 38 {
            "! Needs clarification · "
        } else if width >= 2 {
            "! "
        } else {
            "!"
        }
    }

    pub(super) fn clarification_matches(&self, query: &str) -> bool {
        self.sync_reviews.iter().any(|r| {
            r.heading().to_lowercase().contains(query)
                || "todoist sync".contains(query)
                || r.field.contains(query)
        }) || self.clarification.as_ref().is_some_and(|c| {
            "needs clarification".contains(query)
                || c.reason.to_lowercase().contains(query)
                || c.target
                    .as_ref()
                    .is_some_and(|key| key.to_lowercase().contains(query))
        })
    }
}

impl App {
    pub(super) fn suggested_target(&self, task: &Todo) -> Option<&Todo> {
        let review = task.clarification.as_ref()?;
        if task.completed || !matches!(review.action.as_str(), "link" | "subtask") {
            return None;
        }
        let key = review.target.as_ref()?;
        self.state.todos.iter().find(|t| {
            t.key == *key && t.key != task.key && t.context == task.context && !t.completed
        })
    }

    pub(super) fn clarification_lines(
        &self,
        task: &Todo,
        lines: &mut Vec<Line<'static>>,
        width: usize,
    ) {
        if let Some(review) = task.sync_reviews.first() {
            let mut heading = Line::from(
                format!("! {} · {}", review.heading(), task.sync_reviews.len())
                    .fg(theme::WHEN)
                    .bold(),
            );
            heading.push_span("   :resolve".fg(theme::REQUEST));
            lines.push(heading);
            review.explain(lines);
        }
        let Some(review) = &task.clarification else {
            return;
        };
        let target = self.suggested_target(task);
        let mut heading = Line::from("! Needs clarification".fg(theme::WHEN).bold());
        if self.mode == Mode::Briefing || self.task_focus() {
            if target.is_some() {
                heading.push_span("   :accept-suggestion".fg(theme::REQUEST));
            }
            heading.push_span("   :dismiss".fg(theme::REQUEST));
        }
        lines.push(heading);
        if let Some(target) = target {
            let action = if review.action == "link" {
                "Merge into"
            } else {
                "Subtask of"
            };
            let mut line = Line::from(format!("{action}  ").fg(theme::LABEL));
            line.push_span(clean(&target.key).fg(theme::KEY));
            let available = width.saturating_sub(line.width() + 2);
            if available > 3 {
                line.push_span(format!("  {}", clip(&clean(&target.title), available)));
            }
            lines.push(line);
        }
        lines.push(body::highlight(&review.reason).into());
    }

    pub(super) fn clarification_prompt(&self, task: &Todo, verb: &str) -> Result<String> {
        let source = clean(&task.key);
        let review = task
            .clarification
            .as_ref()
            .context("Review no longer needed")?;
        if verb == "dismiss" {
            return Ok(format!(
                "Clear the flag on {source} and keep the task as is? Enter / Esc"
            ));
        }
        let target = self
            .suggested_target(task)
            .context("Suggestion unavailable")?;
        let key = clean(&target.key);
        let title = clip(&clean(&target.title), 48);
        Ok(if review.action == "link" {
            format!(
                "Move correspondence and notes to {key} ({title}) and remove {source}? Keep {key}’s description and dates. Enter / Esc"
            )
        } else {
            format!(
                "Make {source} a subtask of {key} ({title})? Keep its deadline and correspondence. Enter / Esc"
            )
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::prototype::ui::display_tests::{reader, render_size};
    use serde_json::json;

    fn pending(mode: Mode, action: &str) -> App {
        let mut app = reader();
        let task = &mut app.state.todos[0];
        task.clarification = serde_json::from_value(json!({
            "action": action,
            "target": (action != "review").then_some("PILOT-2"),
            "reason": "Invoice lists a heat pump."
        }))
        .unwrap();
        app.state.page = Some(Default::default());
        app.state.planning.today = "2026-12-17".into();
        app.mode(mode).unwrap();
        if mode == Mode::Briefing {
            app.overview_step(0);
        }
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
    fn review_is_visible_in_both_lists_and_does_not_move_dates() {
        for mode in [Mode::Task, Mode::Briefing] {
            for width in [54, 135] {
                let mut app = pending(mode, "subtask");
                app.monochrome = width == 54;
                let view = screen(&app, width);
                let row = view.lines().find(|line| line.contains("Plan del")).unwrap();
                assert!(row.contains('!'), "{view}");
                if width == 135 {
                    assert!(row.contains("Needs clarification"), "{view}");
                }
                for label in [
                    "Needs clarification",
                    "Subtask of  PILOT-2  File receipt",
                    "Invoice lists a heat pump.",
                    ":accept-suggestion",
                    ":dismiss",
                ] {
                    assert!(view.contains(label), "missing {label} in {view}");
                }
                let due = if mode == Mode::Task {
                    "2026-12-21"
                } else {
                    "21 Dec"
                };
                let position = row.split_once(due).unwrap().0.width();
                app.state.todos[0].clarification = None;
                let plain = screen(&app, width);
                assert_eq!(
                    plain
                        .lines()
                        .find(|line| line.contains("Plan del"))
                        .unwrap()
                        .split_once(due)
                        .unwrap()
                        .0
                        .width(),
                    position
                );
            }
        }
    }

    #[test]
    fn flag_is_searchable_and_included_in_attention_even_without_a_deadline() {
        let mut app = pending(Mode::Briefing, "review");
        app.state.todos[0].deadline = None;
        app.state.todos[0].priority = 4;
        app.state.planning.rank(&app.state.todos).unwrap();
        app.overview_filter("attention").unwrap();
        app.overview_find(Some("clarification"), false).unwrap();
        app.overview_find(Some("heat pump"), false).unwrap();
        let task = app.overview_task().unwrap();
        assert!(task.matches_text("clarification") && task.matches_text("heat pump"));
        let view = screen(&app, 120);
        assert!(view.contains("1 to clarify"), "{view}");
        assert!(view.contains("No deadline · 1") && view.contains("Due today · No tasks"));
        assert!(app.completions().contains(&"dismiss"));
        assert!(!app.completions().contains(&"accept-suggestion"));
        assert!(!view.contains(":accept-suggestion"));
    }

    #[test]
    fn switching_to_another_flagged_task_cannot_redirect_a_dismissal() {
        let dir = Path::new("/nonexistent-pilot");
        let mut app = pending(Mode::Task, "review");
        app.state.todos[1].clarification = serde_json::from_value(json!({
            "action": "review", "reason": "A second question"
        }))
        .unwrap();
        app.begin("dismiss").unwrap();
        app.key(dir, Key::Enter.into()).unwrap();
        app.step_task(1);
        assert_eq!(app.task, "PILOT-2");
        let err = app.key(dir, Key::Enter.into()).unwrap_err();
        assert!(err.to_string().contains("Task changed"));
        assert!(!app.input.as_ref().unwrap().submitted);
    }

    #[test]
    fn confirmation_requires_the_same_task_and_revision_and_escape_preserves_the_flag() {
        let dir = Path::new("/nonexistent-pilot");
        for mode in [Mode::Task, Mode::Briefing] {
            for (action, command, impact) in [
                ("link", "accept-suggestion", "remove PILOT-1"),
                ("subtask", "accept-suggestion", "a subtask of PILOT-2"),
                ("review", "dismiss", "keep the task as is"),
            ] {
                let mut app = pending(mode, action);
                assert!(app.completions().contains(&command));
                app.begin(command).unwrap();
                app.key(dir, Key::Enter.into()).unwrap();
                let input = app.input.as_ref().unwrap();
                assert!(input.confirming());
                assert!(input.hint(&app).contains(impact));
                if command == "accept-suggestion" {
                    assert!(input.hint(&app).contains("PILOT-2 (File receipt)"));
                }
                app.state.todos[0].revision += 1;
                let err = app.key(dir, Key::Enter.into()).unwrap_err();
                assert!(err.to_string().contains("Task changed"));
                assert!(!app.input.as_ref().unwrap().submitted);
                app.key(dir, Key::Esc.into()).unwrap();
                assert!(app.input.is_none());
                assert!(app.state.todos[0].clarification.is_some());
            }
        }
    }
}
