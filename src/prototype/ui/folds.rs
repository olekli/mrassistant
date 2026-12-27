//! Task folds belong to the reader. Expanded headings are skipped by motions,
//! while a collapsed project's row has its own key, never a hidden task's key.
use super::{App, Todo, clean, index, step};
use std::{collections::HashSet, path::Path};

#[derive(Default)]
pub(super) struct Folds {
    closed: HashSet<String>,
}

// Service task keys are PILOT-N. Project names are local to a context.
fn project(task: &Todo) -> String {
    format!(
        "project/{}/{}",
        task.context,
        task.project.as_deref().unwrap_or_default()
    )
}

pub(super) enum Row<'a> {
    Task(&'a Todo, Option<bool>), // None for a leaf, otherwise whether closed
    Project {
        key: String,
        first: &'a Todo,
        count: usize,
    },
}

impl Row<'_> {
    fn key(&self) -> &str {
        match self {
            Self::Task(task, _) => &task.key,
            Self::Project { key, .. } => key,
        }
    }
}

struct Tree<'a> {
    tasks: Vec<&'a Todo>,
    grouped: bool,
    parents: Vec<Option<usize>>,
    branches: HashSet<usize>,
}

impl<'a> Tree<'a> {
    fn new(tasks: Vec<&'a Todo>) -> Self {
        let grouped = tasks.iter().any(|t| t.project.is_some());
        let parents = index::parents(&tasks);
        let branches = parents.iter().flatten().copied().collect();
        Self {
            tasks,
            grouped,
            parents,
            branches,
        }
    }

    fn ancestors(&self, i: usize) -> impl Iterator<Item = usize> + '_ {
        std::iter::successors(Some(i), |i| self.parents[*i])
    }

    fn visible(&self, folds: &Folds) -> Vec<Row<'a>> {
        let mut rows = Vec::new();
        let mut hidden = vec![false; self.tasks.len()];
        let mut offset = 0;
        for group in self.tasks.chunk_by(|a, b| a.project == b.project) {
            let key = project(group[0]);
            if self.grouped && folds.closed.contains(&key) {
                rows.push(Row::Project {
                    key,
                    first: group[0],
                    count: group.len(),
                });
            } else {
                for (n, task) in group.iter().enumerate() {
                    let i = offset + n;
                    hidden[i] = self.parents[i]
                        .is_some_and(|p| hidden[p] || folds.closed.contains(&self.tasks[p].key));
                    if !hidden[i] {
                        let closed = self
                            .branches
                            .contains(&i)
                            .then(|| folds.closed.contains(&task.key));
                        rows.push(Row::Task(task, closed));
                    }
                }
            }
            offset += group.len();
        }
        rows
    }

    fn apply(&self, folds: &mut Folds, key: &str, action: char) -> String {
        let Some(i) = self
            .tasks
            .iter()
            .position(|t| t.key == key || (key.starts_with("project/") && project(t) == key))
        else {
            return key.to_owned();
        };
        let task = self.tasks[i];
        let closed = &mut folds.closed;
        match action {
            'M' => {
                closed.extend(self.branches.iter().map(|&i| self.tasks[i].key.clone()));
                if self.grouped {
                    closed.extend(self.tasks.iter().map(|t| project(t)));
                    return project(task);
                }
                return self.tasks[self.ancestors(i).last().unwrap_or(i)]
                    .key
                    .clone();
            }
            'R' => {
                for t in &self.tasks {
                    closed.remove(&project(t));
                    closed.remove(&t.key);
                }
                return task.key.clone();
            }
            'o' | 'a' if closed.remove(key) => return task.key.clone(),
            'c' | 'a' if key == task.key => {
                // A leaf folds its parent. Repeating zc climbs one level.
                for p in self.ancestors(i) {
                    if self.branches.contains(&p) && closed.insert(self.tasks[p].key.clone()) {
                        return self.tasks[p].key.clone();
                    }
                }
                if self.grouped {
                    closed.insert(project(task));
                    return project(task);
                }
            }
            _ => {}
        }
        key.to_owned()
    }
}

impl App {
    pub(super) fn step_task(&mut self, delta: isize) {
        let delta = if self.focus_mail { 0 } else { delta };
        if !self.vim || self.folds.closed.is_empty() {
            let ids: Vec<_> = self.tasks().iter().map(|t| t.key.as_str()).collect();
            self.task = step(&ids, &self.task, delta).to_owned();
            return;
        }
        let mut folds = std::mem::take(&mut self.folds);
        let tree = Tree::new(self.tasks());
        // A direct jump from linked mail or search should reveal its target,
        // preserving folds outside the path to the selected task.
        if let Some(i) = tree.tasks.iter().position(|t| t.key == self.task) {
            folds.closed.remove(&project(tree.tasks[i]));
            for p in tree.ancestors(i).skip(1) {
                folds.closed.remove(&tree.tasks[p].key);
            }
        }
        let rows = tree.visible(&folds);
        let ids: Vec<_> = rows.iter().map(Row::key).collect();
        self.task = step(&ids, &self.task, delta).to_owned();
        self.folds = folds;
    }

    pub(super) fn fold_tasks(&mut self, dir: &Path, action: char) {
        if !self.vim || !self.task_focus() {
            return;
        }
        let mut folds = std::mem::take(&mut self.folds);
        self.task = Tree::new(self.tasks()).apply(&mut folds, &self.task, action);
        self.folds = folds;
        self.detail = false;
        self.scroll = 0;
        self.select(dir, 0);
    }

    pub(super) fn folded_project(&self) -> Option<String> {
        if !self.task_focus() || !self.task.starts_with("project/") {
            return None;
        }
        let mut tasks = self.tasks().into_iter().filter(|t| project(t) == self.task);
        let name = clean(tasks.next()?.project.as_deref().unwrap_or("No project"));
        let count = tasks.count() + 1;
        Some(format!(
            "{name} ({count})\n\nzo or l to open   zR to expand all"
        ))
    }

    pub(super) fn task_index(&self, width: usize) -> (index::TaskIndex, Option<usize>, usize) {
        let tasks = self.tasks();
        if !self.vim {
            let pos = tasks.iter().position(|t| t.key == self.task);
            return (
                index::todos(&tasks, &self.state.messages, width, pos),
                pos,
                tasks.len(),
            );
        }
        let rows = Tree::new(tasks).visible(&self.folds);
        let pos = rows.iter().position(|r| r.key() == self.task);
        let tasks: Vec<_> = rows
            .iter()
            .map(|r| match r {
                Row::Task(t, _) | Row::Project { first: t, .. } => *t,
            })
            .collect();
        let index = index::task_rows(&tasks, &self.state.messages, width, pos, Some(&rows));
        (index, pos, rows.len())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::prototype::ui::Mode;
    use serde_json::json;

    fn reader() -> App {
        let task = |key: &str, parent: Option<&str>, project: Option<&str>| {
            json!({
                "key": key, "priority": 1, "completed": false, "title": format!("Task {key}"),
                "context": "pilot", "revision":1, "checklist":[], "summary": "",
                "notes": [], "sync": "synced", "project": project, "parent": parent,
            })
        };
        let mut app = App::new(
            serde_json::from_value(json!({
                "status": {"pending": 0, "held": 0, "updates": 0, "automatic": false},
                "projects": [], "messages": [],
                "todos": [
                    task("a", None, Some("A")), task("b", Some("a"), Some("A")),
                    task("c", Some("b"), Some("A")), task("d", None, Some("A")),
                    task("e", Some("a"), Some("B")), task("f", None, None),
                ]
            }))
            .unwrap(),
        );
        app.mode = Mode::Task;
        app.vim = true;
        app.task = "c".into();
        app
    }

    #[test]
    fn closing_a_leaf_selects_an_ancestor_and_skips_hidden_children() {
        let mut app = reader();
        let dir = Path::new(".");
        app.fold_tasks(dir, 'c');
        assert_eq!(app.task, "b");
        app.step_task(1);
        assert_eq!(app.task, "d");
        app.step_task(-1);
        app.fold_tasks(dir, 'c');
        assert_eq!(app.task, "a");
        app.step_task(1);
        assert_eq!(app.task, "d");
        app.step_task(-1);
        app.fold_tasks(dir, 'a');
        app.step_task(2);
        assert_eq!(app.task, "d"); // b remains folded
        app.step_task(-1);
        app.fold_tasks(dir, 'o');
        app.step_task(1);
        assert_eq!(app.task, "c");
    }

    #[test]
    fn folded_project_is_selectable_even_in_a_one_line_window() {
        let mut app = reader();
        let dir = Path::new(".");
        app.fold_tasks(dir, 'M');
        assert!(app.folded_project().unwrap().contains("A (4)"));
        assert!(app.todo().is_none());
        app.step_task(isize::MAX);
        assert!(app.folded_project().unwrap().contains("No project"));
        for height in 1..=4 {
            let (index, pos, count) = app.task_index(80);
            assert_eq!((pos, count), (Some(2), 3));
            let (window, selected) = index.window(height);
            assert_eq!(selected.unwrap() + 1, window.len());
        }
        app.step_task(-isize::MAX);
        app.fold_tasks(dir, 'o');
        assert_eq!(app.task, "a");
        app.step_task(1);
        assert_eq!(app.task, "d");
        app.fold_tasks(dir, 'a');
        assert!(app.folded_project().is_some());
        app.fold_tasks(dir, 'R');
        assert_eq!(app.task, "a");
        assert_eq!(app.task_index(80).2, 6);
    }

    #[test]
    fn direct_jump_opens_only_the_necessary_folds() {
        let mut app = reader();
        let dir = Path::new(".");
        app.fold_tasks(dir, 'M');
        app.task = "c".into();
        app.select(dir, 0);
        assert_eq!(app.task, "c");
        assert_eq!(app.task_index(80).1, Some(2));
        app.step_task(2);
        assert!(app.folded_project().unwrap().contains("B (1)"));
        app.fold_tasks(dir, 'a');
        assert_eq!(app.task, "e");
    }

    #[test]
    fn ungrouped_tasks_fold_without_adding_a_project_heading() {
        let mut app = reader();
        for t in &mut app.state.todos {
            t.project = None;
        }
        let dir = Path::new(".");
        app.fold_tasks(dir, 'M');
        assert_eq!(app.task, "a");
        assert_eq!(app.task_index(80).0.len(), 3);
        app.fold_tasks(dir, 'R');
        assert_eq!(app.task_index(80).0.len(), 6);
        app.vim = false;
        app.fold_tasks(dir, 'M');
        app.step_task(1);
        assert_eq!(app.task, "b");
    }
}
