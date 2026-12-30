//! Reader-only decisions. The selection, review ID and tree token are pinned
//! until the operator explicitly acts. Both views use the same commands.
use super::super::{SyncReview, branch_token};
use super::*;
use anyhow::Context;
use std::collections::BTreeSet;

impl SyncReview {
    pub(super) fn heading(&self) -> &'static str {
        if self.kind == "conflict" {
            "Synchronization conflict"
        } else {
            "Needs clarification"
        }
    }

    fn choices(&self) -> [(&'static str, &'static str); 2] {
        match self.kind.as_str() {
            "conflict" => [("local", "Use mrassistant"), ("remote", "Use Todoist")],
            "unseen" => [("open", "Keep new work open"), ("complete", "Complete all")],
            _ => [("keep", "Keep completed"), ("reopen", "Reopen task")],
        }
    }

    fn value(&self, value: &serde_json::Value) -> String {
        match value {
            serde_json::Value::Null => "—".into(),
            serde_json::Value::String(s) => clean(s),
            serde_json::Value::Bool(true) => "Completed".into(),
            serde_json::Value::Bool(false) => "Open".into(),
            _ if self.field == "priority" => format!("P{value}"),
            _ => value.to_string(),
        }
    }

    pub(super) fn explain(&self, lines: &mut Vec<Line<'static>>) {
        match self.kind.as_str() {
            "conflict" => {
                lines.push(
                    format!(
                        "{} · Last agreement  {}",
                        clean(&self.field),
                        self.value(&self.base)
                    )
                    .fg(theme::QUIET)
                    .into(),
                );
                lines.push(header("mrassistant", &self.value(&self.local)));
                lines.push(header("Todoist", &self.value(&self.remote)));
            }
            "unseen" => {
                lines.push("Completed in Todoist while new subtasks were still local.".into())
            }
            _ => lines.push("New instructions or checklist work arrived during completion.".into()),
        }
    }
}

pub(super) struct Panel {
    key: String,
    revision: i64,
    request_id: Uuid,
    title: String,
    previous_scroll: u16,
    action: Action,
}
enum Action {
    Branch {
        token: String,
        children: Vec<String>,
        expanded: bool,
    },
    Review {
        reviews: Vec<SyncReview>,
        index: usize,
        choice: usize,
        confirm: bool,
    },
}
impl Panel {
    pub(super) fn hints(&self) -> &'static str {
        match &self.action {
            Action::Branch {
                expanded: false, ..
            } => "Enter show subtasks   X complete all   Esc cancel",
            Action::Branch { .. } => "j/k scroll   X complete all   Esc cancel",
            Action::Review { confirm: true, .. } => "X confirm completion   Esc cancel",
            Action::Review { .. } => "j/k choice   h/l field   Enter apply   Esc cancel",
        }
    }
    pub(super) fn lines(&self, app: &App) -> Vec<Line<'static>> {
        let mut lines = vec![
            format!("[{}]  {}", clean(&self.key), clean(&self.title))
                .fg(theme::KEY)
                .bold()
                .into(),
            Line::default(),
        ];
        match &self.action {
            Action::Branch {
                children, expanded, ..
            } => {
                let n = children.len();
                let noun = if n == 1 { "subtask is" } else { "subtasks are" };
                lines.push(
                    format!("Cannot complete task. {n} {noun} still open.")
                        .fg(theme::WHEN)
                        .bold()
                        .into(),
                );
                lines.push(Line::default());
                lines.push("[Enter]  Show open subtasks".into());
                lines.push("[X]      Complete task and all subtasks".into());
                lines.push("[Esc]    Cancel".into());
                if *expanded {
                    lines.push(Line::default());
                    lines.extend(children.iter().cloned().map(Line::from));
                }
            }
            Action::Review {
                reviews,
                index,
                choice,
                confirm,
            } => {
                let review = &reviews[*index];
                lines.push(
                    format!(
                        "{}  ·  {} of {}",
                        review.heading(),
                        index + 1,
                        reviews.len()
                    )
                    .fg(theme::WHEN)
                    .bold()
                    .into(),
                );
                review.explain(&mut lines);
                lines.push(Line::default());
                for (i, (_, label)) in review.choices().into_iter().enumerate() {
                    lines.push(if i == *choice {
                        format!("  › {label}  ").fg(theme::REQUEST).bold().into()
                    } else {
                        format!("    {label}").into()
                    });
                }
                if *confirm {
                    lines.push(Line::default());
                    lines.push(
                        "Press X to complete this task and all open subtasks."
                            .fg(theme::WHEN)
                            .bold()
                            .into(),
                    );
                }
                if !review.affected.is_empty() {
                    lines.push(Line::default());
                    lines.push("Affected tasks".fg(theme::LABEL).into());
                    for key in &review.affected {
                        if let Some(t) = app.state.todos.iter().find(|t| t.key == *key) {
                            lines.push(format!("  {}   {}", clean(key), clean(&t.title)).into());
                        }
                    }
                }
            }
        }
        lines
    }
}

impl App {
    pub(super) fn show_task_decision(&mut self, resolve: bool) -> Result<bool> {
        let t = self.planning_task().context("Select a task first")?;
        let action = if resolve {
            ensure!(
                !t.sync_reviews.is_empty(),
                "No pending synchronization review"
            );
            Action::Review {
                reviews: t.sync_reviews.clone(),
                index: 0,
                choice: 0,
                confirm: false,
            }
        } else {
            // The displayed task index can be folded, grouped by a different
            // project or filtered. Inspect the complete snapshot instead.
            let mut keys = BTreeSet::from([t.key.as_str()]);
            loop {
                let previous = keys.len();
                for child in &self.state.todos {
                    if child.context == t.context
                        && child.parent.as_deref().is_some_and(|p| keys.contains(p))
                    {
                        keys.insert(&child.key);
                    }
                }
                if keys.len() == previous {
                    break;
                }
            }
            let branch: Vec<_> = self
                .state
                .todos
                .iter()
                .filter(|x| keys.contains(x.key.as_str()))
                .collect();
            let children: Vec<_> = branch
                .iter()
                .filter(|x| x.key != t.key && !x.completed)
                .map(|x| format!("  {}   {}", clean(&x.key), clean(&x.title)))
                .collect();
            if children.is_empty() {
                return Ok(false);
            }
            Action::Branch {
                token: branch_token(branch.iter().map(|x| (x.key.clone(), x.revision))),
                children,
                expanded: false,
            }
        };
        let panel = Panel {
            key: t.key.clone(),
            title: t.title.clone(),
            revision: t.revision,
            request_id: Uuid::new_v4(),
            previous_scroll: self.scroll,
            action,
        };
        self.input = None;
        self.preview = Some(Preview::Tasks(panel));
        self.scroll = 0;
        Ok(true)
    }

    pub(super) fn decision_key(&mut self, dir: &Path, key: KeyEvent) -> Result<()> {
        self.notice.clear();
        let Some(Preview::Tasks(p)) = &mut self.preview else {
            return Ok(());
        };
        let previous = p.previous_scroll;
        match key.code {
            Key::Esc | Key::Char('q') => {
                self.preview = None;
                self.scroll = previous;
                return Ok(());
            }
            Key::PageDown => {
                self.scroll = self.scroll.saturating_add(5);
                return Ok(());
            }
            Key::PageUp => {
                self.scroll = self.scroll.saturating_sub(5);
                return Ok(());
            }
            _ => (),
        }
        if key
            .modifiers
            .intersects(KeyModifiers::ALT | KeyModifiers::CONTROL | KeyModifiers::SUPER)
        {
            return Ok(());
        }
        let line = match &mut p.action {
            Action::Branch {
                token, expanded, ..
            } => match key.code {
                Key::Enter => {
                    *expanded = true;
                    return Ok(());
                }
                Key::Char('j') | Key::Down => {
                    self.scroll = self.scroll.saturating_add(1);
                    return Ok(());
                }
                Key::Char('k') | Key::Up => {
                    self.scroll = self.scroll.saturating_sub(1);
                    return Ok(());
                }
                Key::Char('X') => format!("done-tree {token}"),
                _ => return Ok(()),
            },
            Action::Review {
                reviews,
                index,
                choice,
                confirm,
            } => {
                let review = &reviews[*index];
                let option = review.choices()[*choice].0;
                match key.code {
                    Key::Char('X') if *confirm && option == "complete" => (),
                    _ if *confirm => return Ok(()),
                    Key::Char('l' | 'h') | Key::Right | Key::Left => {
                        let next = matches!(key.code, Key::Char('l') | Key::Right);
                        *index =
                            (*index + if next { 1 } else { reviews.len() - 1 }) % reviews.len();
                        *choice = 0;
                        self.scroll = 0;
                        return Ok(());
                    }
                    Key::Char('j' | 'k') | Key::Down | Key::Up => {
                        *choice = 1 - *choice;
                        self.scroll = 0;
                        return Ok(());
                    }
                    Key::Enter if option == "complete" => {
                        *confirm = true;
                        self.scroll = 0;
                        return Ok(());
                    }
                    Key::Enter => (),
                    _ => return Ok(()),
                }
                format!("resolve-sync {} {option}", review.id)
            }
        };
        ensure!(!self.disconnected, "Reconnect before editing");
        let request = Request::Edit(Edit {
            request_id: p.request_id,
            key: p.key.clone(),
            revision: p.revision,
            line,
        });
        let key = p.key.clone();
        let result = call(dir, request);
        self.preview = None;
        self.scroll = previous;
        self.refresh(dir);
        match result {
            Ok(_) => {
                self.notice = format!("{key} saved");
                Ok(())
            }
            Err(err) => {
                if !self.disconnected
                    && self
                        .planning_task()
                        .is_some_and(|t| t.key == key && !t.completed && t.sync_reviews.is_empty())
                {
                    self.show_task_decision(false)?;
                }
                Err(err)
            }
        }
    }
}
