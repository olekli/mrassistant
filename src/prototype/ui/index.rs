//! Single-line indexes. All widths are terminal cells, including padding.
use super::{App, Message, Mode, Todo, body, clean, clip, folds::Row, theme};
use ratatui::{
    style::Stylize,
    text::{Line, Span},
    widgets::ListItem,
};
use std::collections::HashMap;
use unicode_width::UnicodeWidthStr;

pub(super) fn column(text: &str, width: usize) -> String {
    let mut field = clip(text, width);
    field.push_str(&" ".repeat(width - field.width()));
    field
}

pub(super) fn sender(from: &str) -> String {
    let name = from
        .split('<')
        .next()
        .unwrap_or("")
        .trim()
        .trim_matches('"');
    clean(if name.is_empty() { from } else { name })
}

pub(super) fn date(raw: &str, short: bool) -> String {
    let format = if short { "%m-%d" } else { "%Y-%m-%d" };
    chrono::DateTime::parse_from_rfc2822(raw)
        .map(|date| date.format(format).to_string())
        .unwrap_or_else(|_| column(&clean(raw), if short { 5 } else { 10 }))
}

pub(super) fn sequence(n: usize, width: usize) -> String {
    if width >= 58 {
        format!("{:>4} ", n + 1)
    } else {
        " ".into()
    }
}

pub(super) fn triage_badge(line: &str, default: bool) -> &'static str {
    match line.split_whitespace().next().unwrap_or("") {
        "acknowledge" if default => "[~Ack]",
        "ignore" if default => "[~Ignore]",
        "acknowledge" => "[Ack]",
        "needs-reply" => "[Reply]",
        "needs-action" => "[Action]",
        "ignore" => "[Ignore]",
        "ignore-sender" => "[Sender]",
        "assign-task" | "assign-issue" => "[Link]",
        "wrong-context" => "[Move]",
        "add-context" => "[Add]",
        _ => "[Chosen]",
    }
}

pub(super) fn mail(app: &App, messages: &[&Message], width: usize) -> Vec<ListItem<'static>> {
    let archive = app.mode == Mode::Mail;
    let mixed = app.state.slack_preview;
    let name_width = if mixed {
        (width / 5).clamp(5, 15)
    } else {
        (width / if archive && width < 86 { 5 } else { 4 }).clamp(5, 22)
    };
    let label = |m: &Message| {
        if !archive {
            return String::new();
        }
        let context = clean(&m.contexts.join("+"));
        match &m.issue {
            Some(key) => format!("{context}  [{}]", clean(key)),
            None => context,
        }
    };
    let tag_width = messages
        .iter()
        .map(|m| label(m).width())
        .max()
        .unwrap_or_default();
    messages
        .iter()
        .enumerate()
        .map(|(i, m)| {
            // In Triage the unread styling means "needs a decision". Mail
            // keeps displaying the actual state while a choice is staged.
            let choice = app.triage_choice(m);
            // Task correspondence shows the other party. Only the server
            // can identify an archived outgoing copy. A matching From
            // address alone doesn't establish authorship.
            let outgoing = app.mode == Mode::Task && m.sent_copy();
            let new = !outgoing && m.unread() && choice.is_none();
            let flag = if let Some(reply) = &m.reply {
                reply.status().0
            } else if m.ignored {
                "×"
            } else if outgoing {
                "→"
            } else if m.reviewed || choice.is_some() {
                "✓"
            } else if new {
                "N"
            } else {
                "•"
            };
            let mut date_column = String::from("  ");
            if width >= 32 {
                // The sample inbox spans one morning. Show the latest post's
                // time even in a split pane, where the excerpt is very short.
                if mixed && let Ok(at) = chrono::DateTime::parse_from_rfc2822(&m.mail.date) {
                    let format = if width < 88 { "%H:%M" } else { "%m-%d %H:%M" };
                    date_column.push_str(&at.format(format).to_string());
                } else {
                    date_column.push_str(&date(&m.mail.date, width < 48 || archive && width < 75));
                }
                date_column.push_str("  ");
            }
            let name = match &m.reply {
                Some(reply) if m.mail.to.is_empty() => reply.status().1.to_owned(),
                Some(reply) => format!("{} → {}", reply.status().1, clean(&m.mail.to)),
                None if m.slack.is_some() => clean(&m.mail.from),
                None if outgoing && m.mail.to.trim().is_empty() => "You".into(),
                None if outgoing => format!("You → {}", sender(&m.mail.to)),
                None => sender(&m.mail.from),
            };
            let number = if mixed && width < 80 {
                " ".into()
            } else {
                sequence(i, width)
            };
            let prefix_width = number.width() + flag.width() + date_column.width();
            let space = width.saturating_sub(prefix_width + name_width + 2);
            // Use the same right edge and subject width for every decision.
            let tags = if app.mode == Mode::Triage {
                space.saturating_sub(4).min(10)
            } else if archive && space >= tag_width + if mixed { 24 } else { 10 } {
                tag_width + 2
            } else {
                0
            };
            let space = space - tags;
            let subject_width = if space >= 58 {
                (space / 2).min(42)
            } else {
                space
            };
            let sender = format!("{}  ", column(&name, name_width));
            let mut spans = vec![
                number.fg(theme::QUIET),
                if new {
                    flag.fg(theme::KEY).bold()
                } else {
                    flag.fg(theme::QUIET)
                },
                date_column.fg(theme::QUIET),
                if new {
                    sender.bold()
                } else {
                    Span::raw(sender)
                },
            ];
            let reply = i > 0 && messages[i - 1].thread == m.thread;
            if reply {
                let more = messages
                    .get(i + 1)
                    .is_some_and(|next| next.thread == m.thread);
                spans.push(if more { "├─" } else { "└─" }.fg(theme::QUIET));
            }
            let subject = if m.slack.is_some() && m.ignored {
                "Ignored conversation".into()
            } else {
                clean(&m.mail.subject)
            };
            let subject = if subject.is_empty() {
                "(no subject)"
            } else {
                &subject
            };
            let mut available = subject_width.saturating_sub(if reply { 2 } else { 0 });
            if let Some(slack) = &m.slack {
                let mut label = slack.label();
                if subject_width < space {
                    let count = slack.post_count.max(slack.posts.len());
                    if count > 1 {
                        label.push_str(&format!("  ·  {count} posts"));
                    }
                    spans.push(column(&label, available).fg(theme::LABEL));
                    available = 0;
                } else {
                    if available < label.width() + 16 {
                        label = clean(&slack.conversation);
                    }
                    let n = available.min(label.width() + 2);
                    spans.push(column(&label, n).fg(theme::LABEL));
                    available -= n;
                }
            } else if let Some((badge, _)) = m.similarity_flag()
                && (choice.is_none() || m.similar_example || tags < 5)
            {
                let badge = if available >= badge.width() + 4 {
                    badge
                } else {
                    "[~]"
                };
                let n = available.min(badge.width() + 1);
                spans.push(column(badge, n).fg(theme::LABEL).bold());
                available -= n;
            }
            if available > 0 {
                spans.extend(body::highlight(&column(subject, available)));
            }
            if subject_width < space {
                spans.push(" │ ".fg(theme::RULE));
                let width = space - subject_width - 3;
                if m.slack.is_some() {
                    spans.extend(body::highlight(&column(subject, width)));
                } else {
                    spans.push(column(&clean(&m.mail.summary), width).fg(theme::QUIET));
                }
            }
            if app.mode == Mode::Triage && tags > 0 {
                if let Some((line, default)) = choice {
                    let badge = clip(triage_badge(line, default), tags);
                    let color = if default { theme::WHEN } else { theme::REQUEST };
                    spans.push(
                        format!("{}{badge}", " ".repeat(tags - badge.width()))
                            .fg(color)
                            .bold(),
                    );
                }
            } else if tags > 0 {
                let tag = label(m);
                spans.push(format!("{}{tag}", " ".repeat(tags - tag.width())).fg(theme::KEY));
            }
            ListItem::new(Line::from(spans))
        })
        .collect()
}

/// Only expanded projects get a display-only heading. Folded projects count
/// as one actionable row and can occupy the last line of a window.
pub(super) struct TaskIndex {
    items: Vec<ListItem<'static>>,
    headings: Vec<(usize, bool)>, // position, folded
    selected: Option<usize>,
}

impl TaskIndex {
    pub(super) fn len(&self) -> usize {
        self.items.len()
    }

    pub(super) fn window(mut self, height: u16) -> (Vec<ListItem<'static>>, Option<usize>) {
        let height = usize::from(height);
        if height == 0 {
            return (Vec::new(), None);
        }
        let mut start = (self.selected.unwrap_or_default() + 1).saturating_sub(height);
        // Keep the project name visible on a partial group. Never leave a
        // heading alone at the bottom, or replace a selection on tiny screens.
        if start > 0 && height >= 2 && self.headings.binary_search(&(start, true)).is_err() {
            if self
                .headings
                .binary_search_by_key(&(start + 1), |h| h.0)
                .is_ok()
            {
                start += 1;
            } else if let Some(&(heading, false)) =
                self.headings.iter().rev().find(|&&(i, _)| i <= start)
            {
                self.items.swap(start, heading);
            }
        }
        let end = (start + height).min(self.items.len());
        let orphan = end > 0 && self.headings.binary_search(&(end - 1, false)).is_ok();
        self.items.truncate(end - usize::from(orphan));
        self.items.drain(..start);
        (self.items, self.selected.map(|i| i - start))
    }
}

// Use the same edges for folding and drawing. The service supplies parents
// before children, and a task in another project starts its own branch.
pub(super) fn parents(tasks: &[&Todo]) -> Vec<Option<usize>> {
    let mut ancestors = HashMap::new();
    let mut parents = Vec::with_capacity(tasks.len());
    for (i, task) in tasks.iter().enumerate() {
        let parent = task
            .parent
            .as_deref()
            .and_then(|key| ancestors.get(&(task.project.as_deref(), key)).copied());
        parents.push(parent);
        ancestors.insert((task.project.as_deref(), task.key.as_str()), i);
    }
    parents
}

// Keep the vertical line through the children of a task with another sibling below it.
fn branches(tasks: &[&Todo], grouped: bool) -> Vec<String> {
    let parents = parents(tasks);
    let mut last = HashMap::new();
    for (i, task) in tasks.iter().enumerate() {
        last.insert((task.project.as_deref(), parents[i]), i);
    }
    let more = |i: usize| last[&(tasks[i].project.as_deref(), parents[i])] != i;
    (0..tasks.len())
        .map(|i| {
            let mut path = Vec::new();
            let mut node = i;
            while grouped || parents[node].is_some() {
                path.push(if node == i {
                    if more(node) { "├─" } else { "└─" }
                } else if more(node) {
                    "│ "
                } else {
                    "  "
                });
                let Some(parent) = parents[node] else { break };
                if path.len() == 6 {
                    break;
                }
                node = parent;
            }
            path.into_iter().rev().collect()
        })
        .collect()
}

fn task_date(label: &str, value: Option<&str>, width: usize) -> String {
    let Some(value) = value else {
        return " ".repeat(width);
    };
    let date = clean(value.split(['T', ' ']).next().unwrap_or_default());
    format!(
        "{:>width$} {}",
        label,
        column(&date, 10),
        width = width - 11
    )
}

pub(super) fn todos(
    todos: &[&Todo],
    messages: &[Message],
    width: usize,
    selected: Option<usize>,
) -> TaskIndex {
    task_rows(todos, messages, width, selected, None)
}

pub(super) fn task_rows(
    todos: &[&Todo],
    messages: &[Message],
    width: usize,
    selected: Option<usize>,
    folds: Option<&[Row]>,
) -> TaskIndex {
    let grouped = todos.iter().any(|t| t.project.is_some());
    let paths = branches(todos, grouped);
    let tree_width = paths.iter().map(|s| s.width()).max().unwrap_or_default();
    let key_width = todos.iter().map(|t| t.key.width()).max().unwrap_or(0);
    let mut unread = HashMap::new();
    for msg in messages.iter().filter(|m| m.unread() && !m.sent_copy()) {
        if let Some(key) = &msg.issue {
            *unread.entry(key).or_insert(0usize) += 1;
        }
    }
    let count_width = unread
        .values()
        .max()
        .map_or(0, |n| n.to_string().len().max(2));
    let mut prefixes = Vec::with_capacity(todos.len());
    for (i, t) in todos.iter().enumerate() {
        let state = match (t.completed, width >= 58) {
            (true, true) => "Done",
            (false, true) => "Open",
            (true, false) => "✓",
            (false, false) => "○",
        };
        let mut row = Line::from(sequence(i, width));
        if tree_width > 0 {
            row.push_span(column(&paths[i], tree_width + 1).fg(theme::QUIET));
        }
        if let Some(rows) = folds {
            row.push_span(
                match rows[i] {
                    Row::Task(_, Some(true)) => "▸ ",
                    Row::Task(_, Some(false)) => "▾ ",
                    _ => "  ",
                }
                .fg(theme::KEY),
            );
        }
        row.push_span(format!("{state}  "));
        let priority = format!("P{}  ", t.priority);
        row.push_span(if !t.completed && t.priority == 1 {
            priority.fg(theme::WHEN).bold()
        } else {
            priority.into()
        });
        row.push_span(format!("{}  ", column(&clean(&t.key), key_width)).fg(theme::KEY));
        if width >= 76 && count_width > 0 {
            if let Some(n) = unread.get(&t.key) {
                row.push_span(format!("{n:>count_width$}N  ").fg(theme::KEY));
            } else {
                row.push_span(" ".repeat(count_width + 3));
            }
        }
        prefixes.push(row);
    }

    // Reserve date slots once for the whole index, including blank values.
    // On narrow screens share a single slot and prefer the hard deadline.
    let prefix = prefixes.iter().map(Line::width).max().unwrap_or_default();
    let available = width.saturating_sub(prefix + 14);
    let scheduled = todos.iter().any(|t| t.scheduled.is_some());
    let due = todos.iter().any(|t| t.deadline.is_some());
    let date_width = if scheduled && due && available >= 43 {
        43
    } else if scheduled && available >= 22 {
        22
    } else if due && available >= 21 {
        21
    } else {
        0
    };
    let mut index = TaskIndex {
        items: Vec::new(),
        headings: Vec::new(),
        selected: None,
    };
    for (i, (task, mut row)) in todos.iter().zip(prefixes).enumerate() {
        if grouped && (i == 0 || task.project != todos[i - 1].project) {
            let name = clean(task.project.as_deref().unwrap_or("No project"));
            let indent = " ".repeat(sequence(i, width).width());
            if let Some(Row::Project { count, .. }) = folds.map(|rows| &rows[i]) {
                if selected == Some(i) {
                    index.selected = Some(index.items.len());
                }
                index.headings.push((index.items.len(), true));
                index.items.push(ListItem::new(
                    format!("{indent}▸ {name} ({count})")
                        .fg(theme::LABEL)
                        .bold(),
                ));
                continue;
            }
            let marker = if folds.is_some() { "▾ " } else { "" };
            index.headings.push((index.items.len(), false));
            index.items.push(ListItem::new(
                format!("{indent}{marker}{name}").fg(theme::LABEL).bold(),
            ));
        }
        if selected == Some(i) {
            index.selected = Some(index.items.len());
        }
        let title_width = width.saturating_sub(row.width() + date_width);
        let badge = task.clarification_badge(title_width);
        if !badge.is_empty() {
            row.push_span(badge.fg(theme::WHEN).bold());
        }
        row.spans.extend(body::highlight(&column(
            &clean(&task.title),
            title_width - badge.width(),
        )));
        let dates = match date_width {
            43 => {
                task_date("Scheduled", task.scheduled.as_deref(), 22)
                    + &task_date("Deadline", task.deadline.as_deref(), 21)
            }
            22 if task.deadline.is_none() => task_date("Scheduled", task.scheduled.as_deref(), 22),
            21 | 22 => task_date("Deadline", task.deadline.as_deref(), date_width),
            _ => String::new(),
        };
        row.push_span(dates.fg(theme::QUIET));
        index.items.push(ListItem::new(row));
    }
    index
}
