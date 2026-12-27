//! Editable triage decisions belong to a context, not to the mailbox.
//! A blank override keeps an example or match undecided for this review.
use super::*;
use anyhow::{Context, bail};
use std::collections::{BTreeMap, HashSet};

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Scope {
    Current,
    All,
}

struct Candidate<'a> {
    context: &'a str,
    message: &'a Message,
    line: &'a str,
    default: bool,
}

pub(super) enum Dialog {
    Apply {
        choices: Vec<Decision>,
        lines: Vec<Line<'static>>,
    },
    Quit,
}

pub(super) struct Decision {
    review: Review,
    default: bool,
}

#[derive(Default)]
pub(super) struct Triage {
    choices: HashMap<String, HashMap<String, Review>>,
    pub(super) dialog: Option<Dialog>,
    scroll: std::cell::Cell<u16>,
}

impl Triage {
    pub(super) fn revision_advanced(&mut self, id: &str, revision: i64) {
        // A saved note or an acknowledgement advances exactly this revision.
        // Never rebase unrelated edits or reuse an earlier request digest.
        for rows in self.choices.values_mut() {
            if let Some(choice) = rows.get_mut(id)
                && choice.revision == revision
            {
                choice.revision += 1;
                choice.request_id = Uuid::new_v4();
            }
        }
    }

    fn conflicts_with_ignore(&self, id: &str) -> bool {
        self.choices.values().any(|rows| {
            rows.get(id)
                .is_some_and(|c| !matches!(c.line.as_str(), "ignore" | "ignore-sender"))
        })
    }
}

impl App {
    pub(super) fn triage_rows(&self, context: &str) -> Vec<&Message> {
        let mut rows: Vec<_> = self
            .state
            .messages
            .iter()
            .filter(|m| m.needs_triage(context))
            .collect();
        if self.state.page.is_some() || self.reader != Reader::Builtin {
            // Both the reader and the review show live queues oldest first.
            rows.sort_by_key(|row| row.mail.timestamp);
        }
        rows
    }

    fn choice_in(&self, context: &str, id: &str) -> Option<&Review> {
        self.triage.choices.get(context)?.get(id)
    }

    pub(super) fn triage_choice(&self, m: &Message) -> Option<(&str, bool)> {
        if self.mode != Mode::Triage {
            return None;
        }
        self.triage_choice_in(self.context(), m)
    }

    fn triage_choice_in(&self, context: &str, m: &Message) -> Option<(&str, bool)> {
        if !m.needs_triage(context) {
            return None;
        }
        if let Some(choice) = self.choice_in(context, &m.mail.id) {
            return (!choice.line.is_empty()).then_some((choice.line.as_str(), false));
        }
        if m.slack.is_some() {
            return None;
        }
        // A confirmed reference has already been chosen by the user. Keep
        // the example when applying review, even though it matches itself.
        // A failed example still needs attention.
        if m.similar_example {
            return (m.similarity_pending || m.similar_ignored).then_some(("acknowledge", true));
        }
        // An ignore is global, so a manual choice in another context wins.
        (m.similar_ignored
            && !m.ignored
            && !self
                .triage
                .choices
                .values()
                .any(|rows| rows.contains_key(&m.mail.id)))
        .then_some(("ignore", true))
    }

    // A bare action (including its shortcut) toggles the current choice.
    // Supplying different instructions or a different target replaces it.
    pub(super) fn repeats_choice(&self, action: &str, arg: &str) -> bool {
        let Some((line, _)) = self.message().and_then(|m| self.triage_choice(m)) else {
            return false;
        };
        let Ok((current, value)) = parse_line(line) else {
            return false;
        };
        let arg = arg.trim();
        let value = value.unwrap_or_default().trim();
        current == action
            && (arg.is_empty()
                || arg == value
                || (action == "assign-task" && arg.eq_ignore_ascii_case(value)))
    }

    pub(super) fn triage_count(&self) -> usize {
        self.state
            .messages
            .iter()
            .filter(|m| self.triage_choice(m).is_some())
            .count()
    }

    pub(super) fn has_triage_choices(&self) -> bool {
        self.mode == Mode::Triage
            && self.state.messages.iter().any(|m| {
                m.triage_contexts
                    .iter()
                    .any(|name| self.triage_choice_in(name, m).is_some())
            })
    }

    pub(super) fn triage_dirty(&self) -> bool {
        self.triage
            .choices
            .values()
            .any(|rows| rows.values().any(|c| !c.line.is_empty()))
    }

    pub(super) fn staged_messages(
        &self,
        config: &toml_edit::DocumentMut,
    ) -> Result<Vec<(String, String)>> {
        let mut staged = Vec::new();
        for (context, rows) in &self.triage.choices {
            for (id, choice) in rows.iter().filter(|(_, c)| !c.line.is_empty()) {
                if let ("wrong-context" | "add-context", Some(target)) = parse_line(&choice.line)? {
                    ensure!(
                        config.get("contexts").and_then(|v| v.get(target)).is_some(),
                        "A staged action still refers to {target}"
                    );
                }
                staged.push((context.clone(), id.clone()));
            }
        }
        Ok(staged)
    }

    fn set_choice(&mut self, choice: Review) {
        let context = self.context().to_owned();
        self.triage
            .choices
            .entry(context)
            .or_default()
            .insert(choice.message_id.clone(), choice);
    }

    pub(super) fn stage(&mut self, dir: &Path, id: Uuid, line: &str) -> Result<()> {
        ensure!(!self.disconnected, "Reconnect before editing");
        let m = self.message().context("Select a message first")?;
        ensure!(
            m.needs_triage(self.context()),
            "Refresh Triage before choosing an action"
        );
        let (action, arg) = parse_line(line)?;
        ensure!(ACTIONS.contains(&action), "Choose a triage action");
        if self.repeats_choice(action, arg.unwrap_or_default()) {
            return self.clear_choice();
        }
        match action {
            "wrong-context" | "add-context" => {
                let name = arg.context("Choose a context")?;
                ensure!(
                    self.valid_destination(m, name),
                    "Choose a different available context"
                );
            }
            "assign-task" => {
                let key = arg.context("Choose a task")?;
                ensure!(
                    self.state
                        .todos
                        .iter()
                        .any(|task| task.key.eq_ignore_ascii_case(key)
                            && task.context == self.context()),
                    "Choose a task in this context"
                );
            }
            "ignore-sender" => {
                ensure!(m.slack.is_none(), "Ignore sender is for email");
                ensure!(
                    !m.external_source(),
                    "Ignore sender is only available for the primary mailbox"
                );
                m.email_sender()
                    .context("Choose mail with a single From address")?;
            }
            _ => (),
        }
        let choice = Review {
            request_id: id,
            message_id: m.mail.id.clone(),
            revision: m.revision,
            context: Some(self.context().to_owned()),
            line: line.trim().to_owned(),
        };
        self.set_choice(choice);
        self.input = None;
        self.detail = false;
        self.motion.clear_detail();
        self.scroll = 0;
        // A preselected similarity match is a normal navigation target.
        self.select(dir, 1);
        self.notice = format!("Staged {action}");
        Ok(())
    }

    pub(super) fn clear_choice(&mut self) -> Result<()> {
        let m = self.message().context("Select a message first")?;
        let context = self.context().to_owned();
        if m.similar_ignored || m.similar_example {
            self.set_choice(Review {
                request_id: Uuid::new_v4(),
                message_id: m.mail.id.clone(),
                context: Some(context),
                revision: m.revision,
                line: String::new(),
            });
        } else {
            let id = m.mail.id.clone();
            if let Some(rows) = self.triage.choices.get_mut(&context) {
                rows.remove(&id);
            }
        }
        self.input = None;
        self.notice = "Choice cleared · message stays in Triage".into();
        Ok(())
    }

    // Mail can change in another reader while a decision is being considered.
    // Never silently attach old instructions to a new revision.
    pub(super) fn reconcile_choices(&mut self, state: &Snapshot) {
        if self.triage.choices.is_empty() {
            return;
        }
        let by_id: HashMap<_, _> = state
            .messages
            .iter()
            .map(|m| (m.mail.id.as_str(), m))
            .collect();
        let mut removed = 0;
        self.triage.choices.retain(|context, rows| {
            rows.retain(|id, choice| {
                let keep = by_id
                    .get(id.as_str())
                    .is_some_and(|m| m.needs_triage(context));
                removed += usize::from(!keep && !choice.line.is_empty());
                keep
            });
            !rows.is_empty()
        });
        if removed > 0 {
            self.notice = format!("{removed} staged choices cleared because the messages changed");
            self.notice_error = true;
        }
    }
}

impl App {
    pub(super) fn request_quit(&mut self) -> Result<bool> {
        if !self.triage_dirty() {
            return self.quit_reader();
        }
        self.input = None;
        self.triage.dialog = Some(Dialog::Quit);
        self.triage.scroll.set(0);
        Ok(false)
    }

    fn triage_candidates(&self, scope: Scope) -> Result<Vec<Candidate<'_>>> {
        let mut pending = Vec::new();
        for policy in &self.state.policies {
            let context = policy.name.as_str();
            if !policy.triage
                || !policy.has("Triage")
                || (scope == Scope::Current && context != self.context())
            {
                continue;
            }
            for message in self.triage_rows(context) {
                let Some((line, default)) = self.triage_choice_in(context, message) else {
                    continue;
                };
                if let Some(choice) = self.choice_in(context, &message.mail.id) {
                    ensure!(
                        choice.revision == message.revision,
                        "Message changed in {context} · clear or replace the choice on {}",
                        clean(&message.mail.subject)
                    );
                }
                pending.push(Candidate {
                    context,
                    message,
                    line,
                    default,
                });
            }
        }
        Ok(pending)
    }

    // One ignore-sender covers all messages from that address. Choose a
    // single request for it and reject incompatible choices in any context.
    fn sender_rules(&self, pending: &[Candidate<'_>]) -> Result<BTreeMap<String, usize>> {
        let mut rules = BTreeMap::new();
        for (index, row) in pending.iter().enumerate() {
            if row.line == "ignore-sender" {
                let sender = row
                    .message
                    .email_sender()
                    .context("Choose one exact sender")?;
                rules.entry(sender).or_insert(index);
            }
        }
        if !rules.is_empty() {
            for m in &self.state.messages {
                if !m.external_source()
                    && self.triage.conflicts_with_ignore(&m.mail.id)
                    && let Some(sender) = m.email_sender()
                    && rules.contains_key(&sender)
                {
                    bail!("Conflicting choice for {sender} · check ignore-sender");
                }
            }
        }
        Ok(rules)
    }

    fn decision(&self, row: &Candidate<'_>) -> Decision {
        let m = row.message;
        let review = if let Some(choice) = self.choice_in(row.context, &m.mail.id) {
            choice.clone()
        } else {
            Review {
                request_id: Uuid::new_v4(),
                message_id: m.mail.id.clone(),
                revision: m.revision,
                context: Some(row.context.to_owned()),
                line: row.line.to_owned(),
            }
        };
        Decision {
            review,
            default: row.default,
        }
    }

    pub(super) fn review_triage(&mut self, scope: Scope) -> Result<()> {
        ensure!(!self.disconnected, "Reconnect before applying choices");
        let pending = self.triage_candidates(scope)?;
        let rules = self.sender_rules(&pending)?;
        let ignored: HashSet<_> = pending
            .iter()
            .filter(|row| row.line == "ignore")
            .map(|row| &row.message.mail.id)
            .collect();
        let mut suppressed = HashSet::new();
        let mut edited = HashSet::new();
        let mut choices = Vec::new();
        let mut lines = Vec::new();
        let mut default_senders = HashSet::new();
        let mut removed_examples = HashSet::new();
        let mut assignments = HashSet::new();
        let mut task_threads = HashSet::new();
        let mut defaults = 0;
        let mut section = None;
        let mut slack = false;
        let mut imap = false;
        for (index, row) in pending.iter().enumerate() {
            let Candidate {
                context,
                message: m,
                line,
                default,
            } = *row;
            let (action, _) = parse_line(line)?;
            if !rules.is_empty()
                && !m.external_source()
                && let Some(sender) = m.email_sender()
                && rules
                    .get(&sender)
                    .is_some_and(|&selected| index != selected)
            {
                continue;
            }
            // Ignore is global. One request covers every appearance, including
            // an example's suggested acknowledgement in another context.
            if default && action == "acknowledge" && ignored.contains(&m.mail.id) {
                continue;
            }
            if action == "ignore" && !suppressed.insert(&m.mail.id) {
                continue;
            }
            slack |= m.slack.is_some();
            imap |= m.mail.id.starts_with("imap:");
            if action != "acknowledge" && !edited.insert(&m.mail.id) {
                bail!(
                    "Conflicting actions on {} · choose one context for the change",
                    clean(&m.mail.subject)
                );
            }
            if action == "ignore" {
                if default {
                    defaults += 1;
                    default_senders.extend(m.email_sender());
                } else if m.similar_example {
                    removed_examples.extend(m.email_sender());
                }
                ensure!(
                    !self.triage.conflicts_with_ignore(&m.mail.id),
                    "Ignore affects another context's choice for {} · resolve it first",
                    clean(&m.mail.subject)
                );
            }
            if action == "assign-task" {
                ensure!(
                    assignments.insert((context, &m.thread)),
                    "Assign one message per thread · check {}",
                    clean(&m.mail.subject)
                );
            }
            if matches!(action, "needs-action" | "needs-reply" | "assign-task") {
                task_threads.insert((context, &m.thread));
            }
            if scope == Scope::All && section != Some(context) {
                if section.is_some() {
                    lines.push(Line::default());
                }
                lines.push(Line::from(clean(context).fg(theme::LABEL).bold()));
                section = Some(context);
            }
            choices.push(self.decision(row));
            lines.push(Line::from(vec![
                format!("{}  ", choices.len()).fg(theme::QUIET),
                clean(line)
                    .fg(if default { theme::WHEN } else { theme::REQUEST })
                    .bold(),
                if default && m.similar_example {
                    "  · keep trial example".fg(theme::WHEN)
                } else if default {
                    "  · default from similar mail".fg(theme::WHEN)
                } else {
                    Span::default()
                },
            ]));
            lines.push(Line::from(vec![
                "   ".into(),
                if let Some(slack) = &m.slack {
                    format!("{}  ·  ", slack.label()).fg(theme::KEY)
                } else {
                    Span::default()
                },
                clean(&m.mail.from).fg(theme::LABEL),
                format!("  ·  {}", clean(&m.mail.subject)).into(),
            ]));
        }
        if choices.is_empty() {
            bail!(match scope {
                Scope::Current => "No choices in this context",
                Scope::All => "No choices in any context",
            });
        }
        ensure!(
            default_senders.is_disjoint(&removed_examples),
            "Ignoring an example can change its matches · clear or explicitly decide those defaults first"
        );
        // A thread link inherits only to messages in the task's context.
        // W runs acknowledgements and moves before links. A local :apply
        // must also protect choices that weren't included in this review.
        if !task_threads.is_empty() {
            for m in &self.state.messages {
                for (name, rows) in &self.triage.choices {
                    let Some(choice) = rows.get(&m.mail.id).filter(|r| !r.line.is_empty()) else {
                        continue;
                    };
                    if scope == Scope::All
                        && !matches!(
                            parse_line(&choice.line)?.0,
                            "needs-action" | "needs-reply" | "assign-task"
                        )
                    {
                        continue;
                    }
                    if m.contexts.iter().any(|other| {
                        other != name && task_threads.contains(&(other.as_str(), &m.thread))
                    }) {
                        bail!(
                            "Linking this thread affects a choice in {name} · check {}",
                            clean(&m.mail.subject)
                        );
                    }
                }
            }
        }
        let mut heading = vec![Line::from(
            format!(
                "Apply {} · {}",
                count_label(choices.len()),
                match scope {
                    Scope::All => "All contexts".to_owned(),
                    Scope::Current => clean(self.context()),
                }
            )
            .fg(theme::KEY)
            .bold(),
        )];
        if defaults > 0 {
            heading.push(Line::from(
                format!(
                    "Includes {defaults} suggested Ignore {} from similar mail.",
                    if defaults == 1 { "action" } else { "actions" }
                )
                .fg(theme::WHEN),
            ));
        }
        if !suppressed.is_empty() {
            heading.push(Line::from(
                "Ignore applies in every context.".fg(theme::WHEN),
            ));
        }
        if !removed_examples.is_empty() {
            heading.push(Line::from(
                "Ignoring a trial example also removes it from similarity matching."
                    .fg(theme::WHEN),
            ));
        }
        for sender in rules.keys() {
            heading.push(Line::from(
                format!("Hide all current and future mail from {sender} in every context.")
                    .fg(theme::ERROR),
            ));
        }
        if !task_threads.is_empty() {
            heading.push(Line::from(
                "Task links can include other messages in the thread. No mail will be sent."
                    .fg(theme::QUIET),
            ));
        }
        if slack {
            heading.push(Line::from(
                "Slack review is local. Needs reply creates a task only.".fg(theme::QUIET),
            ));
        }
        if imap {
            heading.push(Line::from(
                "Additional mailbox review is local. Needs reply creates a task only."
                    .fg(theme::QUIET),
            ));
        }
        heading.push(Line::default());
        heading.append(&mut lines);
        self.triage.dialog = Some(Dialog::Apply {
            choices,
            lines: heading,
        });
        self.input = None;
        self.triage.scroll.set(0);
        Ok(())
    }

    pub(super) fn triage_overlay(
        &self,
        frame: &mut Frame,
        main: Rect,
        info: Rect,
        footer: Rect,
    ) -> bool {
        let Some(dialog) = &self.triage.dialog else {
            return false;
        };
        let (lines, status, hints) = match dialog {
            Dialog::Apply { lines, .. } => (
                lines.clone(),
                "Esc returns to your choices",
                "Enter apply   j/k scroll   Esc back",
            ),
            Dialog::Quit => (
                vec![
                    Line::from(
                        "Discard all staged triage choices and quit?"
                            .fg(theme::WHEN)
                            .bold(),
                    ),
                    Line::from("This includes choices in other contexts. Nothing will be applied."),
                ],
                "Press W in Triage to review all contexts before quitting",
                "y discard and quit   Esc back",
            ),
        };
        let text = Paragraph::new(lines).wrap(Wrap { trim: false });
        let area = render::inset(main);
        let max = text
            .line_count(area.width)
            .saturating_sub(area.height as usize)
            .min(u16::MAX as usize) as u16;
        let scroll = self.triage.scroll.get().min(max);
        self.triage.scroll.set(scroll);
        frame.render_widget(text.scroll((scroll, 0)), area);
        frame.render_widget(Paragraph::new(status.fg(theme::QUIET)), info);
        frame.render_widget(Paragraph::new(theme::hints(hints)), footer);
        true
    }

    pub(super) fn triage_key(&mut self, dir: &Path, key: KeyEvent) -> Result<bool> {
        let scroll = &self.triage.scroll;
        match key.code {
            Key::Esc | Key::Char('q' | 'n') => self.triage.dialog = None,
            Key::Char('c') if key.modifiers.contains(KeyModifiers::CONTROL) => {
                self.triage.dialog = None
            }
            Key::Down | Key::Char('j') => scroll.set(scroll.get().saturating_add(1)),
            Key::Up | Key::Char('k') => scroll.set(scroll.get().saturating_sub(1)),
            Key::PageDown => scroll.set(scroll.get().saturating_add(8)),
            Key::PageUp => scroll.set(scroll.get().saturating_sub(8)),
            Key::Char('y')
                if key.modifiers.is_empty() && matches!(self.triage.dialog, Some(Dialog::Quit)) =>
            {
                self.triage.dialog = None;
                return self.quit_reader();
            }
            Key::Enter if matches!(self.triage.dialog, Some(Dialog::Apply { .. })) => {
                if let Some(Dialog::Apply { choices, .. }) = self.triage.dialog.take() {
                    self.apply_triage(dir, choices)?;
                }
            }
            _ => (),
        }
        Ok(false)
    }

    // Validate the frozen confirmation list against one snapshot. A new
    // match waits for the next review, and a withdrawn default stops this one.
    fn check_triage(&self, choices: &[Decision]) -> Result<String> {
        let current: HashMap<_, _> = self
            .state
            .messages
            .iter()
            .map(|m| (&m.mail.id, m))
            .collect();
        let mut contexts = HashSet::new();
        for choice in choices {
            let r = &choice.review;
            let context = r.context.as_deref().context("Missing review context")?;
            ensure!(
                self.state
                    .policies
                    .iter()
                    .any(|p| p.name == context && p.triage && p.has("Triage"))
                    && current
                        .get(&r.message_id)
                        .is_some_and(|m| m.revision == r.revision
                            && self.triage_choice_in(context, m)
                                == Some((r.line.as_str(), choice.default))),
                "Triage changed in {context} · review again before applying"
            );
            contexts.insert(context);
        }
        Ok(if contexts.len() == 1 {
            clean(contexts.into_iter().next().unwrap())
        } else {
            format!("{} contexts", contexts.len())
        })
    }

    fn apply_triage(&mut self, dir: &Path, mut choices: Vec<Decision>) -> Result<()> {
        self.refresh(dir);
        ensure!(!self.disconnected, "Could not refresh · no choices applied");
        let scope = self.check_triage(&choices)?;
        // Ignore/move before linking threads, and link to an existing task
        // before any needs-* instruction can create a task on that thread.
        choices.sort_by_key(|d| match d.review.line.split_whitespace().next() {
            Some("wrong-context" | "add-context") => 1,
            Some("assign-task") => 2,
            Some("needs-reply" | "needs-action") => 3,
            _ => 0,
        });
        let total = choices.len();
        let mut drafts = Vec::new();
        let mut task = None;
        let mut failure = None;
        let mut acknowledged = HashMap::new();
        for (i, choice) in choices.into_iter().enumerate() {
            let mut review = choice.review;
            let context = review.context.clone().context("Missing review context")?;
            let message = review.message_id.clone();
            // Acknowledgements are per context, but the revision belongs to
            // the message. Only follow increments from our own successful calls.
            if let Some(&next) = acknowledged.get(&message) {
                review.revision = next;
                if let Some(staged) = self.choice_in(&context, &message) {
                    review.request_id = staged.request_id;
                }
            }
            let revision = review.revision;
            let ack = review.line == "acknowledge";
            let result = match call(dir, Request::Review(review)) {
                Ok(result) => result,
                Err(err) => {
                    failure = Some((i, context, err));
                    break;
                }
            };
            if let Some(rows) = self.triage.choices.get_mut(&context) {
                rows.remove(&message);
            }
            if ack {
                self.triage.revision_advanced(&message, revision);
                acknowledged.insert(message.clone(), revision + 1);
            }
            if let Some(key) = result["issue"].as_str() {
                self.mail_by_parent.entry(key.to_owned()).or_insert(message);
                if context == self.context() {
                    task = Some(key.to_owned());
                }
            }
            if let Some(id) = result["draft"]
                .as_str()
                .and_then(|id| id.parse::<Uuid>().ok())
            {
                drafts.push(id);
            }
        }
        self.refresh(dir);
        self.detail = false;
        self.scroll = 0;
        self.motion.clear_detail();
        if let Some(key) = &task {
            self.task = key.clone();
        }
        for id in &drafts {
            self.select_draft(dir, *id);
        }
        if let Some((i, context, err)) = failure {
            bail!(
                "Confirmed {i} of {total} · stopped in {context} · check remaining choices · {err}"
            );
        }
        self.notice = format!("Applied {} in {scope}", count_label(total));
        self.notice_error = false;
        if let Some(key) = task {
            self.notice.push_str(&format!(" · {key}"));
        }
        if !drafts.is_empty() {
            self.notice.push_str(" · Draft requested");
        }
        // Only move after a complete batch and a successful final refresh.
        // Another context may have gained or lost mail as a result of Apply.
        if self.disconnected {
            bail!(
                "{} · refresh failed, check the queue before continuing",
                self.notice
            );
        }
        self.advance_triage_context(dir)
            .with_context(|| format!("{} · could not switch contexts", self.notice))
    }

    fn has_pending_triage(&self, context: &str) -> bool {
        self.state.messages.iter().any(|m| m.needs_triage(context))
    }

    pub(super) fn has_triage(&self, index: usize) -> bool {
        let policy = &self.state.policies[index];
        policy.triage && policy.has(Mode::Triage.label()) && self.has_pending_triage(&policy.name)
    }

    pub(super) fn select_initial_view(&mut self, dir: &Path) -> Result<()> {
        // Preferences have already sorted the header. The provisional first
        // context has not actually been shown and must not enter history.
        if let Some(first) = (0..self.state.policies.len()).find(|&i| self.has_triage(i)) {
            self.move_context(first)?;
            self.enter_view(Mode::Triage);
            self.select(dir, 0);
            Ok(())
        } else {
            self.open_global_briefing()
        }
    }

    fn advance_triage_context(&mut self, dir: &Path) -> Result<()> {
        let policies = &self.state.policies;
        let next = (1..policies.len())
            .map(|offset| (self.context_index + offset) % policies.len())
            .find(|&index| self.has_triage(index));
        if let Some(index) = next {
            self.choose_context(dir, index)?;
        } else if !self.has_pending_triage(self.context())
            && self.policy().has(Mode::Briefing.label())
        {
            // Briefing is global. Reset its scope without switching the working session.
            self.open_global_briefing()?;
        }
        Ok(())
    }
}

fn count_label(n: usize) -> String {
    format!("{n} choice{}", if n == 1 { "" } else { "s" })
}

#[cfg(test)]
mod tests {
    use super::*;
    fn queue() -> App {
        let mut app = display_tests::reader();
        app.mode = Mode::Triage;
        for row in &mut app.state.messages {
            row.issue = None;
            row.mail.seen = false;
            row.mail.from = "List <list@example.test>".into();
            row.contexts.push("studio".to_owned());
            row.resolve_triage(&app.state.policies);
            app.live_bodies
                .insert(row.mail.fingerprint.clone(), "Body".into());
        }
        app
    }

    fn stage(app: &mut App, line: &str) {
        app.stage(Path::new("/nonexistent-pilot"), Uuid::new_v4(), line)
            .unwrap();
    }

    #[test]
    fn no_argument_shortcuts_stage_and_clear_without_an_editor() {
        let dir = Path::new("/nonexistent-pilot");
        for vim in [false, true] {
            for (key, action) in [
                ('A', "acknowledge"),
                ('x', "ignore"),
                ('X', "ignore-sender"),
            ] {
                let mut app = queue();
                app.vim = vim;
                app.detail = true;
                app.key(dir, Key::Char(key).into()).unwrap();
                assert!(app.input.is_none() && app.triage.dialog.is_none());
                assert_eq!(app.selected, "reply");
                assert!(!app.detail);
                assert_eq!(
                    app.triage_choice(&app.state.messages[0]),
                    Some((action, false))
                );
                assert!(app.state.messages[0].unread());
                app.key(dir, Key::Char('k').into()).unwrap();
                app.key(dir, Key::Char(key).into()).unwrap();
                assert_eq!(app.selected, "first");
                assert!(app.input.is_none() && !app.triage_dirty());
            }
        }
    }

    #[test]
    fn ignore_example_warns_at_review_without_a_per_message_prompt() {
        let mut app = queue();
        app.state.messages[0].similar_example = true;
        let dir = Path::new("/nonexistent-pilot");
        app.key(dir, Key::Char('x').into()).unwrap();
        assert!(app.input.is_none());
        app.review_triage(Scope::Current).unwrap();
        let Some(Dialog::Apply { lines, .. }) = &app.triage.dialog else {
            panic!()
        };
        assert!(
            lines
                .iter()
                .any(|line| line.to_string().contains("removes it"))
        );
    }

    #[test]
    fn startup_prefers_the_leftmost_queue_even_with_a_non_triage_default() {
        let dir = Path::new("/nonexistent-pilot");
        let mut app = queue();
        app.selected.clear();
        app.select_initial_view(dir).unwrap();
        assert_eq!(app.context(), "pilot");
        assert_eq!(app.selected, "first");

        // A suggested action still needs Apply. Header order takes precedence
        // over message order when the first queue is empty.
        app.state.messages[0].triage_contexts = vec!["personal".into()];
        app.state.messages[1].triage_contexts = vec!["studio".into()];
        app.state.messages[1].similar_ignored = true;
        app.select_initial_view(dir).unwrap();
        assert_eq!(app.context(), "studio");
        assert_eq!(app.mode, Mode::Triage);
        assert_eq!(app.selected, "reply");

        app.change_context(0).unwrap();
        app.mode(Mode::Task).unwrap();
        app.select_initial_view(dir).unwrap();
        assert_eq!(app.context(), "studio");
        assert_eq!(app.mode, Mode::Triage);
    }

    #[test]
    fn empty_startup_opens_global_briefing_without_changing_the_working_context() {
        let dir = Path::new("/nonexistent-pilot");
        let mut app = queue();
        app.state.messages.clear();
        app.select_initial_view(dir).unwrap();
        assert_eq!(app.context(), "pilot");
        assert_eq!(app.mode, Mode::Briefing);

        // Explicit navigation to the empty queue remains possible.
        app.mode(Mode::Triage).unwrap();
        app.select(dir, 0);
        assert_eq!(app.mode, Mode::Triage);
        assert!(app.message().is_none());
    }

    #[test]
    fn advance_wraps_to_first_undecided_row_and_skips_empty_and_automatic_contexts() {
        let mut app = queue();
        let dir = Path::new("/nonexistent-pilot");
        app.context_index = 2; // personal, followed by automatic Orders
        app.selected = "first".into();
        app.state.messages[0].similar_ignored = true;
        app.advance_triage_context(dir).unwrap();
        assert_eq!(app.context(), "pilot");
        assert_eq!(app.selected, "reply");
        assert_eq!(app.triage_choice(app.message().unwrap()), None);

        // Skip empty studio and continue to personal. A shared selection
        // must not take precedence over the new context's first row.
        app.state.messages[0].similar_ignored = false;
        for m in &mut app.state.messages {
            m.triage_contexts = vec!["personal".into()];
        }
        app.selected = "reply".into();
        app.advance_triage_context(dir).unwrap();
        assert_eq!(app.context(), "personal");
        assert_eq!(app.selected, "first");

        // No other context has a queue. Stay on the current selection.
        app.selected = "reply".into();
        app.advance_triage_context(dir).unwrap();
        assert_eq!(app.context(), "personal");
        assert_eq!(app.selected, "reply");
        assert_eq!(app.mode, Mode::Triage);
    }

    #[test]
    fn finishing_the_last_queue_opens_all_work_at_the_first_deadline() {
        let dir = Path::new("/nonexistent-pilot");
        let mut app = queue();
        app.state.todos[0].context = "studio".into();
        app.state.planning.today = "2026-12-17".into();
        app.state.todos[1].priority = 2;
        app.state.planning.rank(&app.state.todos).unwrap();
        app.mode(Mode::Briefing).unwrap();
        app.overview_filter("attention").unwrap();
        app.overview_filter("context:pilot").unwrap();
        assert_eq!(app.overview_task().unwrap().key, "PILOT-2");
        app.mode(Mode::Triage).unwrap();
        app.state.messages.truncate(1);
        app.state.messages[0].triage_contexts = vec!["pilot".into()];
        app.state.messages[0].similar_ignored = true;
        app.select(dir, 0);
        app.advance_triage_context(dir).unwrap();
        // Even a row with a suggested action still needs Apply.
        assert_eq!(app.context(), "pilot");
        assert_eq!(app.mode, Mode::Triage);
        app.state.messages[0].triage_contexts.clear();
        app.advance_triage_context(dir).unwrap();
        assert_eq!(app.context(), "pilot");
        assert_eq!(app.mode, Mode::Briefing);
        assert_eq!(app.overview_task().unwrap().key, "PILOT-1");
        app.overview_step(1);
        assert_eq!(app.overview_task().unwrap().key, "PILOT-2");
    }

    #[test]
    fn opening_triage_uses_the_first_n_and_normal_navigation_keeps_staged_rows() {
        let dir = Path::new("/nonexistent-pilot");
        for reader in [Reader::Builtin, Reader::NeoMutt] {
            let mut app = queue();
            app.reader = reader;
            app.state.messages[0].similar_example = true;
            app.state.messages[0].similar_ignored = true;
            app.selected.clear();
            app.select(dir, 0);
            assert_eq!(app.selected, "reply");
            app.select(dir, -1);
            app.select(dir, 0);
            assert_eq!(app.selected, "first");

            // A manual choice, a suggestion, and a cleared default should
            // each behave the same on entry from any other view.
            stage(&mut app, "needs-action File invoice");
            app.select(dir, -1);
            app.mode(Mode::Mail).unwrap();
            app.mode(Mode::Triage).unwrap();
            app.select(dir, 0);
            assert_eq!(app.selected, "reply");
            stage(&mut app, "acknowledge");
            app.mode(Mode::Triage).unwrap();
            app.select(dir, 0);
            assert_eq!(app.selected, "first"); // everything staged
            app.clear_choice().unwrap();
            app.select(dir, 1);
            app.mode(Mode::Triage).unwrap();
            app.select(dir, 0);
            assert_eq!(app.selected, "first");
            assert_eq!(app.triage_choice(app.message().unwrap()), None);
        }
    }

    #[test]
    fn overrides_are_scoped_and_cross_context_ignores_do_not_discard_work() {
        let mut app = queue();
        app.state.messages[0].similar_ignored = true;
        assert_eq!(
            app.triage_choice(&app.state.messages[0]),
            Some(("ignore", true))
        );
        assert!(!app.triage_dirty());
        stage(&mut app, "needs-action File invoice");
        assert_eq!(app.selected, "reply");
        app.change_context(1).unwrap();
        assert_eq!(app.triage_count(), 0);
        app.selected = "first".into();
        stage(&mut app, "ignore");
        assert!(app.review_triage(Scope::Current).is_err());
        app.selected = "first".into();
        app.clear_choice().unwrap();
        assert_eq!(app.triage_count(), 0);
        app.change_context(0).unwrap();
        assert_eq!(
            app.triage_choice(&app.state.messages[0]),
            Some(("needs-action File invoice", false))
        );
        app.mode(Mode::Mail).unwrap();
        assert_eq!(app.triage_count(), 0);
        assert!(app.triage_dirty());
        assert!(!app.request_quit().unwrap());
        assert!(matches!(app.triage.dialog, Some(Dialog::Quit)));
        assert!(
            !app.key(Path::new("/nonexistent-pilot"), Key::Esc.into())
                .unwrap()
        );
        assert!(app.triage.dialog.is_none());
        assert!(app.triage_dirty());
        assert!(!app.request_quit().unwrap());
        assert!(
            app.key(Path::new("/nonexistent-pilot"), Key::Char('y').into())
                .unwrap()
        );
    }

    #[test]
    fn stale_instructions_remain_editable_but_are_never_applied_blindly() {
        let mut app = queue();
        stage(&mut app, "needs-reply Thursday");
        let before = app.choice_in("pilot", "first").unwrap().request_id;
        app.triage.revision_advanced("first", 1);
        app.state.messages[0].revision = 2;
        assert_ne!(before, app.choice_in("pilot", "first").unwrap().request_id);
        app.review_triage(Scope::Current).unwrap();
        app.triage.dialog = None;
        app.state.messages[0].revision = 3;
        assert!(
            app.review_triage(Scope::Current)
                .unwrap_err()
                .to_string()
                .contains("clear or replace")
        );
        assert_eq!(app.triage_count(), 1);
        app.selected = "first".into();
        assert!(!app.completions().contains(&"edit"));
        app.begin("needs-reply Friday").unwrap();
        app.submit(Path::new("/nonexistent-pilot")).unwrap();
        assert_eq!(
            app.choice_in("pilot", "first").unwrap().line,
            "needs-reply Friday"
        );
        app.review_triage(Scope::Current).unwrap();
        assert_eq!(app.choice_in("pilot", "first").unwrap().revision, 3);
    }

    #[test]
    fn sender_suppression_is_one_request_and_rejects_a_contradictory_choice() {
        let mut app = queue();
        stage(&mut app, "ignore-sender");
        stage(&mut app, "acknowledge");
        assert_eq!(app.selected, "reply");
        assert!(
            app.review_triage(Scope::Current)
                .unwrap_err()
                .to_string()
                .contains("Conflicting")
        );
        stage(&mut app, "ignore");
        app.review_triage(Scope::Current).unwrap();
        let Some(Dialog::Apply { choices, .. }) = app.triage.dialog else {
            panic!()
        };
        assert_eq!(choices.len(), 1);
        assert_eq!(choices[0].review.line, "ignore-sender");
    }

    #[test]
    fn global_review_deduplicates_sender_rules_without_losing_other_work() {
        let mut app = queue();
        stage(&mut app, "ignore-sender");
        app.change_context(1).unwrap();
        app.selected = "reply".into();
        stage(&mut app, "needs-reply Keep this note");
        assert!(app.review_triage(Scope::All).is_err());
        assert!(app.triage.dialog.is_none());
        assert_eq!(
            app.choice_in("studio", "reply").unwrap().line,
            "needs-reply Keep this note"
        );
        stage(&mut app, "ignore-sender");
        app.review_triage(Scope::All).unwrap();
        let Some(Dialog::Apply { choices, .. }) = app.triage.dialog else {
            panic!()
        };
        assert_eq!(choices.len(), 1);
        assert_eq!(choices[0].review.context.as_deref(), Some("pilot"));
        assert_eq!(choices[0].review.line, "ignore-sender");
    }

    #[test]
    fn global_review_checks_other_context_revisions_and_competing_task_links() {
        let mut app = queue();
        stage(&mut app, "needs-action File invoice");
        app.change_context(1).unwrap();
        app.selected = "reply".into();
        stage(&mut app, "needs-reply Confirm Friday");
        assert!(app.review_triage(Scope::All).is_err());
        // Separate memberships in one thread don't inherit each other's task.
        for (m, context) in app.state.messages.iter_mut().zip(["pilot", "studio"]) {
            m.contexts = vec![context.into()];
            m.resolve_triage(&app.state.policies);
        }
        app.review_triage(Scope::All).unwrap();
        let Some(Dialog::Apply { choices, .. }) = app.triage.dialog.take() else {
            panic!()
        };
        assert_eq!(app.check_triage(&choices).unwrap(), "2 contexts");
        app.state.messages[0].revision += 1;
        assert!(app.check_triage(&choices).is_err());
        assert!(app.review_triage(Scope::All).is_err());
        assert_eq!(app.check_triage(&choices[1..]).unwrap(), "studio");
        assert_eq!(app.context(), "studio");
    }

    #[test]
    fn deleting_an_example_must_not_silently_approve_its_matches() {
        let mut app = queue();
        app.state.messages[0].similar_example = true;
        app.state.messages[0].similar_ignored = true;
        app.state.messages[1].similar_ignored = true;
        assert_eq!(app.triage_count(), 2);
        stage(&mut app, "ignore");
        assert_eq!(app.selected, "reply");
        assert!(app.review_triage(Scope::Current).is_err());
        app.clear_choice().unwrap();
        app.review_triage(Scope::Current).unwrap();
    }
}
