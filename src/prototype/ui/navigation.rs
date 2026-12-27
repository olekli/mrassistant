//! Single-pane navigation and synchronization with the workspace bars.
use super::*;
use ratatui::{Terminal, backend::Backend};

// swap-pane -Z unzooms the window internally. The reader's PTY can briefly
// report the split width even after tmux has restored the full window.
// Query this reader by pane ID, including when Session has focus.
pub(super) fn reader_area() -> Option<Rect> {
    let output = Command::new("tmux")
        .args(["display-message", "-p", "-t"])
        .arg(std::env::var_os("TMUX_PANE")?)
        .arg("#{pane_width} #{pane_height}")
        .stdin(Stdio::null())
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    let (width, height) = std::str::from_utf8(&output.stdout)
        .ok()?
        .trim()
        .split_once(' ')?;
    let area = Rect::new(0, 0, width.parse().ok()?, height.parse().ok()?);
    (!area.is_empty()).then_some(area)
}

pub(super) fn resize_reader<B: Backend>(
    terminal: &mut Terminal<B>,
    measure: impl FnOnce() -> Option<Rect>,
) -> io::Result<()> {
    let current = terminal.get_frame().area();
    let size = terminal.size()?;
    // Keep ordinary frames local. Even a resize to the current dimensions
    // clears Ratatui's buffers, so only resize on a genuine layout change.
    if size != current.as_size() {
        let area = measure().unwrap_or(Rect::new(0, 0, size.width, size.height));
        if area != current {
            terminal.resize(area)?;
        }
    }
    Ok(())
}

#[derive(Default)]
pub(super) struct WorkspaceBars {
    // pilot.py initially puts the first configured session in the workspace.
    active_context: usize,
    last: Option<(Mode, Vec<String>, usize, bool)>,
    last_cursor: Option<(String, String)>,
    last_sync: Option<sync::Stamp>,
}

impl WorkspaceBars {
    pub(super) fn sync(&mut self, app: &mut App) -> Result<()> {
        // The global selector can also be opened from Codex. Keep the
        // reader's inline selector separate so it can't consume Codex input.
        let cursor = app.bar_cursor.as_ref().map(|cursor| {
            let kind = if cursor.contexts { "Context" } else { "Mode" };
            let name = cursor
                .index
                .map(|i| cursor.labels[i].as_str())
                .unwrap_or("");
            (format!("{kind}/{name}"), cursor.prefix.clone())
        });
        let cursor = cursor.or_else(|| {
            app.pending_context.map(|index| {
                (
                    format!("Context/{}", app.state.policies[index].name),
                    String::new(),
                )
            })
        });
        // The control client must never consume keystrokes that arrived
        // on the reader's PTY while the previous frame was loading.
        let mut command = Command::new("tmux");
        command.stdin(Stdio::null()).stderr(Stdio::null());
        let moving = self.last_cursor != cursor;
        if moving {
            if let Some((pick, prefix)) = &cursor {
                command.args([
                    "set-option",
                    "-g",
                    "@pilot_reader_pick",
                    pick,
                    ";",
                    "set-option",
                    "-g",
                    "@pilot_reader_prefix",
                    prefix,
                ]);
            } else {
                command.args([
                    "set-option",
                    "-gu",
                    "@pilot_reader_pick",
                    ";",
                    "set-option",
                    "-gu",
                    "@pilot_reader_prefix",
                ]);
            }
        }
        // Ordinary list navigation and unchanged polls stay entirely local.
        let counts = app.context_counts();
        let attention = app.ledger_count();
        let pending = app.triage_dirty();
        let changed = self.active_context != app.context_index;
        let stamp = app.mail_stamp();
        let tick = stamp != self.last_sync;
        let update = self.last != Some((app.mode, counts.clone(), attention, pending));
        if !changed && !update && !moving && !tick {
            return Ok(());
        }
        // Ready the destination before exposing its name or starting a
        // provider. Keep the pane swap and bar changes in one tmux command.
        if changed {
            if moving {
                command.arg(";");
            }
            // Session focus can change directly in tmux, without a reader
            // event. Read it in the same round trip, before the pane swap.
            command.args([
                "display-message",
                "-p",
                "-t",
                "pilot:0.0",
                "#{pane_active}",
                ";",
            ]);
            self.swap_session(app, &mut command)?;
        }
        if update {
            if changed || moving {
                command.arg(";");
            }
            command.args([
                "set-option",
                "-g",
                "@pilot_view",
                app.mode.label(),
                ";",
                "set-option",
                "-g",
                "@pilot_ledger_attention",
                &attention.to_string(),
                ";",
                "set-option",
                "-g",
                "@pilot_pending",
                if pending { "1" } else { "0" },
            ]);
            for (name, suffix) in app.contexts().zip(&counts) {
                command.args([";", "set-option", "-g", &format!("@count_{name}"), suffix]);
            }
        }
        if tick {
            if moving || changed || update {
                command.arg(";");
            }
            command.args([
                "set-option",
                "-g",
                "@pilot_sync",
                stamp.as_ref().map_or("", |s| s.text.as_str()),
                ";",
                "set-option",
                "-g",
                "@pilot_fetch_short",
                stamp
                    .as_ref()
                    .and_then(|s| s.compact.as_deref())
                    .unwrap_or(""),
                ";",
                "set-option",
                "-g",
                "@pilot_sync_alert",
                if stamp.as_ref().is_some_and(|s| s.alert) {
                    "1"
                } else {
                    "0"
                },
            ]);
        }
        let output = command.output()?;
        ensure!(output.status.success(), "Cannot update the workspace bars");
        if changed {
            let old = &app.state.policies[self.active_context].name;
            if let Some(view) = app.last_views.get_mut(old) {
                view.session = output.stdout.starts_with(b"1\n");
            }
        }
        self.last_cursor = cursor;
        self.last_sync = stamp;
        self.active_context = app.context_index;
        self.last = Some((app.mode, counts, attention, pending));
        Ok(())
    }

    fn swap_session(&self, app: &App, command: &mut Command) -> Result<()> {
        let new = app.work_pane(app.context_index)?;
        let old = app.work_pane(self.active_context)?;
        let previous = &app.state.policies[self.active_context].name;
        if app.pod_context(previous) {
            let _ = Command::new("tmux")
                .args(["delete-buffer", "-b", &format!("pilot-vibe-{previous}")])
                .stderr(Stdio::null())
                .status();
        }
        let context = app.context();
        if !app.policy().has("Session") {
            // The workspace keeps the reader in pane 1. Hide the parked
            // placeholder whether the user started in Session or a split.
            command.args([
                "select-pane",
                "-Z",
                "-t",
                "pilot:0.1",
                ";",
                "if-shell",
                "-F",
                "-t",
                "pilot:0.1",
                "#{==:#{window_zoomed_flag},0}",
                "resize-pane -Z -t pilot:0.1",
                ";",
            ]);
        }
        command.args([
            "swap-pane",
            "-d",
            "-Z",
            "-s",
            &new,
            "-t",
            &old,
            ";",
            "set-option",
            "-g",
            "@pilot_context",
            context,
            ";",
            "wait-for",
            "-S",
            &format!("start-{context}"),
        ]);
        if app.policy().has("Session") {
            let target = if app.restore_session {
                "pilot:0.0"
            } else {
                "pilot:0.1"
            };
            command.args([
                ";",
                "if-shell",
                "-F",
                "-t",
                target,
                "#{==:#{pane_active},0}",
                &format!("select-pane -Z -t {target}"),
            ]);
        }
        Ok(())
    }
}

pub(super) struct BarCursor {
    labels: Vec<String>,
    contexts: bool,
    index: Option<usize>,
    prefix: String,
}

impl BarCursor {
    fn matching(&self, prefix: &str) -> Vec<usize> {
        self.labels
            .iter()
            .enumerate()
            .filter(|(_, label)| {
                label
                    .get(..prefix.len())
                    .is_some_and(|p| p.eq_ignore_ascii_case(prefix))
            })
            .map(|(i, _)| i)
            .collect()
    }

    fn complete(&mut self, reverse: bool) {
        let Some(index) = self.index else { return };
        let matches = self.matching(&self.prefix);
        if matches.len() == 1 {
            self.prefix = self.labels[index].to_ascii_lowercase();
            return;
        }
        let Some(pos) = matches.iter().position(|&i| i == index) else {
            return;
        };
        let n = matches.len();
        let next = if reverse {
            (pos + n - 1) % n
        } else {
            (pos + 1) % n
        };
        self.index = Some(matches[next]);
    }

    fn navigate(&mut self, current: usize, reverse: bool) {
        self.prefix.clear();
        self.index.get_or_insert(current);
        self.complete(reverse);
    }

    fn edit(&mut self, current: usize, key: Key) {
        match key {
            Key::Tab | Key::BackTab => self.complete(key == Key::BackTab),
            Key::Backspace => {
                self.prefix.pop();
                self.index = if self.prefix.is_empty() {
                    Some(current)
                } else {
                    self.matching(&self.prefix).first().copied()
                };
            }
            Key::Left | Key::Up => self.navigate(current, true),
            Key::Right | Key::Down => self.navigate(current, false),
            Key::Char(c) if c.is_ascii_alphanumeric() || matches!(c, '-' | '_') => {
                let prefix = format!("{}{}", self.prefix, c.to_ascii_lowercase());
                let first = self.matching(&prefix).first().copied();
                // A literal k completes "task". Otherwise j/k leave prefix
                // matching and move through the whole bar like the arrows.
                if first.is_none() && matches!(c, 'j' | 'k') {
                    self.navigate(current, c == 'k');
                } else if prefix.len() <= 32 {
                    self.prefix = prefix;
                    self.index = first;
                }
            }
            _ => (),
        }
    }

    pub(super) fn hint(&self, width: u16) -> &'static str {
        match (self.index, width) {
            (None, _) => "No match   Backspace edit   Esc cancel",
            (_, 57..) if !self.prefix.is_empty() => {
                "Tab complete   Enter choose   Backspace edit   Esc cancel"
            }
            (_, 75..) => {
                "Type name   Tab complete   j next   k previous   Enter choose   Esc cancel"
            }
            (_, 54..) => "Type name   Tab complete   j/k move   Enter   Esc",
            _ => "Type   Tab   j/k   Enter   Esc",
        }
    }
}

impl App {
    // Both workspace bars notify the reader through one pane-local option.
    // Consume it even when an edit prevents switching. A bare F5 is a no-op.
    pub(super) fn workspace_choice(&mut self, dir: &Path) -> Result<()> {
        let reader = std::env::var("TMUX_PANE")?;
        let result = Command::new("tmux")
            .args([
                "show-options",
                "-pqv",
                "-t",
                &reader,
                "@pilot_choice",
                ";",
                "set-option",
                "-pu",
                "-t",
                &reader,
                "@pilot_choice",
            ])
            .output()?;
        ensure!(result.status.success(), "Cannot read workspace selection");
        let choice = std::str::from_utf8(&result.stdout)?.trim();
        if choice.is_empty() {
            return Ok(());
        }
        if (choice.starts_with("Mode/") && choice != "Mode/Session")
            || self.input.is_some()
            || self.reserve.is_some()
            || self.outbox_editing()
        {
            let status = Command::new("tmux")
                .args(["select-pane", "-Z", "-t", &reader])
                .stderr(Stdio::null())
                .status()?;
            ensure!(status.success(), "Cannot focus the reader");
        }
        ensure!(
            self.input.is_none() && self.reserve.is_none() && !self.outbox_editing(),
            "Finish or cancel the current edit first"
        );
        self.preview = None;
        if matches!(choice, "Previous" | "Next") {
            self.step_context(dir, choice == "Previous")
        } else if let Some(name) = choice.strip_prefix("Context/")
            && let Some(index) = self.state.policies.iter().position(|p| p.name == name)
        {
            self.choose_context(dir, index)
        } else if let Some(name) = choice.strip_prefix("Mode/")
            && let Some(index) = self.policy().views.iter().position(|s| s == name)
        {
            self.choose_view(dir, index)
        } else {
            anyhow::bail!("Unknown workspace selection");
        }
    }

    // Triage membership already reflects review state and routing policy.
    // Count each shared message in every queue that still contains it.
    fn context_counts(&self) -> Vec<String> {
        let mut totals: HashMap<&str, (usize, usize)> = HashMap::new();
        for row in &self.state.messages {
            if row.reply.is_none() {
                for name in &row.triage_contexts {
                    totals.entry(name).or_default().0 += 1;
                }
            }
        }
        for task in self.state.todos.iter().filter(|task| !task.completed) {
            totals.entry(&task.context).or_default().1 += 1;
        }
        self.contexts()
            .map(|name| {
                let (mail, tasks) = totals.get(name).copied().unwrap_or_default();
                format!(" {mail}M {tasks}T")
            })
            .collect()
    }

    // Called only after editors, confirmations, prefixes and selectors
    // have had their usual chance to consume the first key.
    pub(super) fn queue_context_key(&mut self, key: KeyEvent) -> bool {
        let mut modifiers = key.modifiers;
        if matches!(key.code, Key::Char('{' | '}' | '<' | '>')) {
            modifiers.remove(KeyModifiers::SHIFT);
        }
        let Some(direction) =
            self.preferences.bindings().iter().position(|(binding, _)| {
                binding.code == key.code && binding.modifiers == modifiers
            })
        else {
            return false;
        };
        let index = self.pending_context.unwrap_or(self.context_index);
        let len = self.state.policies.len();
        self.pending_context = Some((index + if direction == 0 { len - 1 } else { 1 }) % len);
        self.motion.count = 0;
        true
    }

    fn commit_context_steps(&mut self, dir: &Path, loaded: bool) -> Result<()> {
        if let Some(index) = self.pending_context.take()
            && index != self.context_index
        {
            // A superseded load never became visible. Do not give that
            // context a remembered view just because we passed through.
            if !loaded {
                self.remember_view();
            }
            self.open_context(dir, index)?;
        }
        Ok(())
    }

    // Treat consecutive shortcuts as one destination. A held key moves
    // the highlight without starting sessions or opening mail on the way.
    pub(super) fn finish_context_steps(
        &mut self,
        dir: &Path,
        mut highlight: impl FnMut(&mut App) -> Result<()>,
    ) -> Result<Option<Event>> {
        let mut show = Instant::now() + Duration::from_millis(100);
        let mut due = Instant::now() + Duration::from_millis(50);
        let mut loaded = false;
        loop {
            // A zero timeout skips crossterm's Unix input buffer entirely.
            let wait = due
                .saturating_duration_since(Instant::now())
                .max(Duration::from_millis(1));
            if !event::poll(wait)? {
                if self.pending_context.is_none() {
                    return Ok(None);
                }
                self.commit_context_steps(dir, loaded)?;
                // Check for more steps queued during a slow archive/body
                // read before displaying the result or waking the session.
                loaded = true;
                due = Instant::now();
                continue;
            }
            match event::read()? {
                Event::Key(key)
                    if key.kind == KeyEventKind::Press && self.queue_context_key(key) =>
                {
                    let now = Instant::now();
                    due = now + Duration::from_millis(85);
                    // Never publish an intermediate result of a cold read.
                    if !loaded && now >= show {
                        highlight(self)?;
                        show = now + Duration::from_millis(40);
                    }
                }
                // The next draw automatically uses the latest size.
                Event::Resize(..) => (),
                other => {
                    self.commit_context_steps(dir, loaded)?;
                    return Ok(Some(other));
                }
            }
        }
    }

    fn step_context(&mut self, dir: &Path, previous: bool) -> Result<()> {
        let len = self.state.policies.len();
        let delta = if previous { len - 1 } else { 1 };
        self.motion.count = 0;
        self.choose_context(dir, (self.context_index + delta) % len)
    }

    // Only explicit non-text shortcuts travel from the Session pane to
    // the reader. Editors keep their input.
    pub(super) fn bind_context_shortcuts(&self) -> Result<()> {
        let pane = std::env::var("TMUX_PANE")?;
        for ((_, key), choice) in self
            .preferences
            .bindings()
            .into_iter()
            .zip(["Previous", "Next"])
        {
            if let Some(key) = key {
                let mut command = Command::new("tmux");
                command.args(["bind-key", "-n", &key]);
                // NeoMutt cannot bind NUL (Ctrl-Space). Reuse the bar's
                // handoff so the pager can return its selected message.
                if self.reader == Reader::NeoMutt {
                    command.args([
                        "set-option",
                        "-p",
                        "-t",
                        &pane,
                        "@pilot_choice",
                        choice,
                        r"\;",
                        "send-keys",
                        "-t",
                        &pane,
                        "F5",
                    ]);
                } else {
                    command.args(["send-keys", "-t", &pane, &key]);
                }
                let status = command.stderr(Stdio::null()).status()?;
                ensure!(status.success(), "Cannot bind context shortcut");
            }
        }
        Ok(())
    }

    fn choose_view(&mut self, dir: &Path, index: usize) -> Result<()> {
        let Some(label) = self.policy().views.get(index) else {
            anyhow::bail!("View unavailable")
        };
        if label == "Session" {
            return self.session();
        }
        let Some(mode) = Mode::reader(label) else {
            anyhow::bail!("Unsupported view")
        };
        // An explicit choice opens the default scope. Following a link back
        // to Briefing still restores the user's filter and selected task.
        if mode == Mode::Briefing {
            return self.open_global_briefing();
        }
        // The reader can already be in Triage behind the Session pane.
        if mode != self.mode || matches!(mode, Mode::Triage | Mode::Outbox) {
            self.mode(mode)?;
            self.scroll = 0;
            self.select(dir, 0);
        }
        Ok(())
    }

    pub(super) fn choose_context(&mut self, dir: &Path, index: usize) -> Result<()> {
        if index == self.context_index {
            return Ok(());
        }
        self.remember_view();
        self.open_context(dir, index)
    }

    fn open_context(&mut self, dir: &Path, index: usize) -> Result<()> {
        self.move_context(index)?;
        let remembered = self
            .last_views
            .get(self.context())
            .copied()
            .filter(|view| self.policy().has(view.reader.label()));
        if self.has_triage(index) {
            self.enter_view(Mode::Triage);
        } else if let Some(view) = remembered {
            self.enter_view(view.reader);
            self.restore_session = view.session && self.policy().has("Session");
        } else if self.policy().has("Outbox") && self.check_outbox(dir) {
            // The check has already loaded the selected context's drafts.
            self.enter_view(Mode::Outbox);
            return Ok(());
        } else {
            self.enter_view(Mode::Task);
        }
        self.select(dir, 0);
        Ok(())
    }

    fn current_choice(&self, contexts: bool) -> usize {
        if contexts {
            self.context_index
        } else {
            self.policy()
                .views
                .iter()
                .position(|name| name == self.mode.label())
                .unwrap_or(0)
        }
    }

    pub(super) fn open_bar(&mut self, contexts: bool) {
        self.bar_cursor = Some(BarCursor {
            labels: if contexts {
                self.contexts().map(str::to_owned).collect()
            } else {
                self.policy().views.clone()
            },
            contexts,
            index: Some(self.current_choice(contexts)),
            prefix: String::new(),
        });
    }

    pub(super) fn select_bar(&mut self, dir: &Path, key: Key) -> Result<()> {
        let Some(mut cursor) = self.bar_cursor.take() else {
            return Ok(());
        };
        match key {
            Key::Esc | Key::Char('q') => return Ok(()),
            Key::Enter => {
                if let Some(index) = cursor.index {
                    return if cursor.contexts {
                        self.choose_context(dir, index)
                    } else {
                        self.choose_view(dir, index)
                    };
                }
            }
            _ => cursor.edit(self.current_choice(cursor.contexts), key),
        }
        self.bar_cursor = Some(cursor);
        Ok(())
    }

    pub(super) fn bars(&self, frame: &mut Frame, header: Rect, footer: Rect) {
        let contexts = self
            .contexts()
            .zip(self.context_counts())
            .map(|(name, suffix)| format!("{name}{suffix}"));
        let modes = self.policy().views.iter().map(|name| {
            if name == "Ledger" {
                format!("Ledger {}", self.ledger_count())
            } else {
                name.clone()
            }
        });
        self.bar_row(frame, header, true, contexts);
        let footer = if let Some(stamp) = self.mail_stamp()
            && footer.width >= 36
        {
            let (width, label) = match &stamp.compact {
                Some(short) if footer.width < 64 => (19, short),
                Some(_) => (31, &stamp.text),
                None => (18, &stamp.text),
            };
            let [modes, sync] =
                Layout::horizontal([Constraint::Min(0), Constraint::Length(width)]).areas(footer);
            let color = if stamp.alert {
                theme::ERROR
            } else {
                theme::QUIET
            };
            frame.render_widget(
                Paragraph::new(format!("{label} "))
                    .right_aligned()
                    .fg(color)
                    .bg(theme::NAV),
                sync,
            );
            modes
        } else {
            footer
        };
        self.bar_row(frame, footer, false, modes);
    }

    fn bar_row(
        &self,
        frame: &mut Frame,
        area: Rect,
        contexts: bool,
        items: impl Iterator<Item = String>,
    ) {
        let (key, title, current) = if contexts {
            ("C", " Contexts │ ", self.context_index)
        } else {
            ("M", " Modes │ ", self.current_choice(false))
        };
        let cursor = self.bar_cursor.as_ref().filter(|c| c.contexts == contexts);
        let selected = cursor.map_or_else(
            || {
                if contexts {
                    self.pending_context.or(Some(current))
                } else {
                    Some(current)
                }
            },
            |c| c.index,
        );
        let prefix = if let Some(c) = cursor.filter(|c| !c.prefix.is_empty()) {
            // Reserve room for the highlighted item on narrow terminals.
            let query = clip(&c.prefix, usize::from(area.width.saturating_sub(17).max(1)));
            let marker = if c.index.is_none() { "?" } else { "" };
            let pad = if area.width < 46 { "" } else { " " };
            format!("{pad}{key} {query}{marker} ")
        } else if area.width < 46 {
            key.to_owned()
        } else {
            title.to_owned()
        };
        let mut line = Line::default();
        let mut center = 0;
        for (i, label) in items.enumerate() {
            let item = if i == current {
                format!("[{label}]")
            } else {
                format!(" {label} ")
            };
            if selected == Some(i) {
                center = line.width() + item.width() / 2;
                let style = match (cursor, self.monochrome) {
                    (None, true) => Style::new().reversed(),
                    (None, false) => Style::new()
                        .fg(theme::KEY)
                        .bg(theme::TAB)
                        .bold()
                        .underlined(),
                    (Some(_), true) => Style::new().reversed().bold().underlined(),
                    (Some(_), false) => self.selection().bold().underlined(),
                };
                line.push_span(Span::styled(item, style));
            } else {
                line.push_span(item);
            }
        }

        // Match tmux's list=focus. Scroll the row, leaving the label fixed
        // and reserving one cell for each edge that has content beyond it.
        let [title, list] = Layout::horizontal([
            Constraint::Length(prefix.width() as u16),
            Constraint::Min(0),
        ])
        .areas(area);
        let style = Style::default().fg(theme::INK).bg(theme::NAV);
        frame.render_widget(Paragraph::new(prefix).style(style.fg(theme::KEY)), title);
        let width = usize::from(list.width);
        let overflow = line.width().saturating_sub(width);
        let start = center.saturating_sub(width / 2).min(overflow);
        let left = u16::from(start > 0);
        let right = u16::from(start < overflow);
        let [before, visible, after] = Layout::horizontal([
            Constraint::Length(left),
            Constraint::Min(0),
            Constraint::Length(right),
        ])
        .areas(list);
        frame.render_widget(Paragraph::new("‹").style(style), before);
        frame.render_widget(Paragraph::new("›").style(style), after);
        frame.render_widget(
            Paragraph::new(line)
                .style(style)
                .scroll((0, start as u16 + left)),
            visible,
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use Key::*;
    use ratatui::{Terminal, backend::TestBackend};
    use serde_json::json;

    #[test]
    fn temporary_split_does_not_clear_or_resize_the_reader() -> io::Result<()> {
        let full = Rect::new(0, 0, 200, 32);
        let split = Rect::new(0, 0, 116, 32);
        let mut terminal = Terminal::with_options(
            TestBackend::new(full.width, full.height),
            ratatui::TerminalOptions {
                viewport: ratatui::Viewport::Fixed(full),
            },
        )?;
        terminal.draw(|frame| frame.render_widget("Triage", frame.area()))?;
        resize_reader(&mut terminal, || panic!("unchanged size queried tmux"))?;

        terminal.backend_mut().resize(split.width, split.height);
        resize_reader(&mut terminal, || Some(full))?;
        assert_eq!(terminal.get_frame().area(), full);
        assert_eq!(terminal.backend().buffer()[(1, 0)].symbol(), "r");

        // The same PTY dimensions are genuine when the user requests a split.
        resize_reader(&mut terminal, || Some(split))?;
        assert_eq!(terminal.get_frame().area(), split);
        terminal.backend_mut().resize(full.width, full.height);
        resize_reader(&mut terminal, || Some(full))?;
        assert_eq!(terminal.get_frame().area(), full);
        Ok(())
    }

    fn reader() -> App {
        App::new(
            serde_json::from_value(json!({
                "status": {"pending": 0, "held": 0, "updates": 0, "automatic": false},
                "projects": [], "messages": [], "todos": []
            }))
            .unwrap(),
        )
    }

    fn press(app: &mut App, keys: &[Key]) {
        for &key in keys {
            assert!(
                !app.key(Path::new("."), KeyEvent::new(key, KeyModifiers::NONE))
                    .unwrap()
            );
        }
    }

    fn bar(app: &App, width: u16) -> (String, String) {
        let mut terminal = Terminal::new(TestBackend::new(width, 2)).unwrap();
        terminal
            .draw(|frame| app.bars(frame, Rect::new(0, 0, width, 1), Rect::new(0, 1, width, 1)))
            .unwrap();
        let line = usize::from(!app.bar_cursor.as_ref().unwrap().contexts);
        let row = terminal
            .backend()
            .buffer()
            .content()
            .chunks(width.into())
            .nth(line)
            .unwrap();
        (
            row.iter().map(|c| c.symbol()).collect(),
            row.iter()
                .filter(|c| c.bg == theme::FOCUS)
                .map(|c| c.symbol())
                .collect::<String>()
                .trim()
                .to_owned(),
        )
    }

    #[test]
    fn reader_shortcuts_work_in_both_keymaps_and_leave_text_input_alone() {
        for vim in [false, true] {
            let mut app = reader();
            app.vim = vim;
            press(&mut app, &[Char('m'), F(2), F(3)]);
            assert_eq!(app.mode, Mode::Mail);
            press(&mut app, &[Char('t')]);
            assert_eq!(app.mode, Mode::Task);
            press(&mut app, &[Char('u')]);
            assert_eq!(app.mode, Mode::Triage);
            app.key(Path::new("."), KeyEvent::new(Char('b'), KeyModifiers::ALT))
                .unwrap();
            assert_eq!(app.mode, Mode::Briefing);
            let control = |c| KeyEvent::new(Char(c), KeyModifiers::CONTROL);
            app.key(Path::new("."), control(' ')).unwrap();
            app.commit_context_steps(Path::new("."), false).unwrap();
            assert_eq!(app.context_index, app.state.policies.len() - 1);
            app.key(Path::new("."), control('t')).unwrap();
            app.commit_context_steps(Path::new("."), false).unwrap();
            press(
                &mut app,
                &[Char('/'), Char(']'), Char('m'), Char('u'), Char('t')],
            );
            app.key(Path::new("."), control(' ')).unwrap();
            app.key(Path::new("."), control('t')).unwrap();
            assert_eq!(app.context_index, 0);
            assert!(app.pending_context.is_none());
            assert_eq!(app.input.as_ref().unwrap().text(), "]mut");
            assert_eq!(app.mode, Mode::Briefing);
        }
    }

    #[test]
    fn context_visits_prioritize_triage_then_history_then_outgoing_then_tasks() -> Result<()> {
        let dir = Path::new("/nonexistent-pilot");
        let mut app = display_tests::reader();
        let draft = &mut app.state.messages[0];
        draft.contexts = vec!["studio".into()];
        draft.reply = Some(Reply {
            id: Uuid::new_v4(),
            source: String::new(),
            state: "ready".into(),
            body: "A draft for Studio".into(),
            problem: None,
            senders: Vec::new(),
            bcc: None,
        });
        let mut sent = draft.clone();
        sent.contexts = vec!["personal".into()];
        sent.mail.id = "sent".into();
        sent.reply.as_mut().unwrap().state = "sent".into();
        app.state.messages.push(sent);

        app.select_initial_view(dir)?;
        assert_eq!(app.mode, Mode::Briefing);
        assert!(app.last_views.is_empty());
        app.choose_context(dir, 1)?;
        assert_eq!(app.mode, Mode::Outbox);
        assert!(app.message().is_none());
        app.choose_context(dir, 2)?;
        assert_eq!(app.mode, Mode::Task);
        app.choose_context(dir, 0)?;
        assert_eq!(app.mode, Mode::Briefing);
        app.choose_context(dir, 1)?;
        assert_eq!(app.mode, Mode::Outbox);
        app.mode(Mode::Mail)?;
        app.choose_context(dir, 2)?;
        app.choose_context(dir, 1)?;
        assert_eq!(app.mode, Mode::Mail);
        app.choose_context(dir, 2)?;
        let new = &mut app.state.messages[1];
        new.contexts = vec!["studio".into()];
        new.issue = None;
        new.triage_contexts = new.contexts.clone();
        app.choose_context(dir, 1)?;
        assert_eq!(app.mode, Mode::Triage);
        assert_eq!(app.selected, "reply");
        Ok(())
    }

    #[test]
    fn startup_obeys_local_order_and_leaves_skipped_contexts_unvisited() -> Result<()> {
        let dir = Path::new("/nonexistent-pilot");
        let mut app = display_tests::reader();
        let prefs = Preferences::parse(
            "context_order: [bestellungen, studio, pilot]",
            &app.server_order,
        )?;
        app.apply_preferences(prefs);
        app.context_index = 0;
        app.mode = app.default_view();
        let row = &mut app.state.messages[1];
        row.contexts.push("studio".to_owned());
        row.issue = None;
        row.resolve_triage(&app.state.policies);
        app.select_initial_view(dir)?;
        assert_eq!(app.context(), "studio");
        assert_eq!(app.mode, Mode::Triage);
        app.choose_context(dir, 0)?;
        assert_eq!(app.context(), "bestellungen");
        assert_eq!(app.mode, Mode::Task);
        Ok(())
    }

    #[test]
    fn shortcut_burst_skips_fallback_views_and_keeps_a_round_trip_in_place() {
        let mut app = reader();
        app.state.policies = crate::prototype::policy::starter().unwrap();
        app.mode = Mode::Triage;
        app.selected = "unreviewed".into();
        app.scroll = 14;
        let dir = Path::new(".");
        let next = KeyEvent::new(Char('t'), KeyModifiers::CONTROL);
        for _ in 0..app.state.policies.len() {
            assert!(app.queue_context_key(next));
        }
        assert_eq!(app.pending_context, Some(0));
        app.commit_context_steps(dir, false).unwrap();
        assert_eq!(app.context(), "misc");
        assert_eq!(app.mode, Mode::Triage);
        assert_eq!(app.selected, "unreviewed");
        assert_eq!(app.scroll, 14);
        assert!(app.pending_context.is_none());

        // The selector owns its keystrokes, including configured shortcuts.
        app.open_bar(true);
        app.key(dir, next).unwrap();
        assert!(app.pending_context.is_none());
        assert_eq!(app.context(), "misc");
    }

    #[test]
    fn header_counts_each_triage_membership_and_only_open_tasks_in_every_view() {
        let mut app = crate::prototype::ui::display_tests::reader();
        app.state.messages[1].triage_contexts = vec!["pilot".into(), "studio".into()];
        app.state.todos[1].completed = true;
        for mode in [
            Mode::Triage,
            Mode::Mail,
            Mode::Task,
            Mode::Briefing,
            Mode::Calendar,
            Mode::Outbox,
            Mode::Ledger,
        ] {
            app.mode = mode;
            let counts = app.context_counts();
            assert_eq!(counts[0], " 1M 1T");
            assert_eq!(counts[1], " 1M 0T");
            assert!(counts[2..].iter().all(|count| count == " 0M 0T"));
        }
    }

    #[test]
    fn starter_catalog_navigates_both_ledgers_without_a_session() {
        for vim in [false, true] {
            let mut app = reader();
            app.vim = vim;
            app.state.policies = crate::prototype::policy::starter().unwrap();
            app.select_initial_view(Path::new(".")).unwrap();
            assert_eq!(app.context(), "misc");
            assert_eq!(app.mode, Mode::Briefing);
            press(&mut app, &[Char('?')]);
            let guide = app
                .preview
                .as_ref()
                .unwrap()
                .lines(&app, 120)
                .iter()
                .map(Line::to_string)
                .collect::<Vec<_>>()
                .join("\n");
            assert!(
                guide.contains("invoices  →  Space m  Ledger")
                    && guide.contains("orders  →  Space m  Ledger")
            );
            assert!(!guide.contains("Session") && !guide.contains("Toggle split"));
            press(&mut app, &[Esc, Char(' '), Char('c'), Char('i'), Enter]);
            assert_eq!(app.context(), "invoices");
            assert_eq!(app.mode, Mode::Task);
            press(&mut app, &[Char(' '), Char('m'), Char('l'), Enter]);
            assert_eq!(app.mode, Mode::Ledger);
            assert!(app.finance_context());
            assert!(app.ledger_filters().contains(&"receipts"));
            press(&mut app, &[Char(' '), Char('c'), Char('o'), Enter]);
            assert_eq!(app.context(), "orders");
            assert_eq!(app.mode, Mode::Task);
            press(&mut app, &[Char(' '), Char('m'), Char('l'), Enter]);
            assert!(app.order_focus());
            assert!(app.ledger_filters().contains(&"returns"));
            press(&mut app, &[Char(' '), Char('c'), Char('m'), Enter]);
            assert_eq!(app.mode, Mode::Briefing);
            press(&mut app, &[Char(' '), Char('c'), Char('i'), Enter]);
            assert_eq!(app.mode, Mode::Ledger);
            assert!(app.session().is_err() && app.insert_selection().is_err());
            app.workspace = true;
            app.state.page = Some(Default::default());
            press(&mut app, &[Char('?')]);
            let guide = app
                .preview
                .as_ref()
                .unwrap()
                .lines(&app, 120)
                .iter()
                .map(Line::to_string)
                .collect::<Vec<_>>()
                .join("\n");
            assert!(guide.contains("Ctrl-w O") && guide.contains("standalone"));
            assert!(!guide.contains("Session") && !guide.contains(":link-order"));
        }
    }

    #[test]
    fn tab_completes_unique_prefixes_and_cycles_shared_matches_inline() {
        let mut app = reader();
        press(&mut app, &[Char(' '), Char('c'), Char('P')]);
        assert_eq!(bar(&app, 70).1, "[pilot 0M 0T]");
        press(&mut app, &[Tab]);
        assert_eq!(bar(&app, 22).1, "personal 0M 0T");
        press(&mut app, &[BackTab]);
        assert_eq!(bar(&app, 70).1, "[pilot 0M 0T]");
        press(&mut app, &[Char('e'), Tab]);
        let (header, selected) = bar(&app, 70);
        assert!(header.contains("C personal"));
        assert_eq!(selected, "personal 0M 0T");
        assert_eq!(app.context(), "pilot");
        press(&mut app, &[Enter]);
        assert_eq!(app.context(), "personal");
        assert_eq!(app.mode, Mode::Task);
        press(&mut app, &[Char('u')]);

        press(&mut app, &[Char(' '), Char('m'), Char('t'), Tab]);
        assert_eq!(bar(&app, 70).1, "Task");
        press(&mut app, &[Char('a'), Char('s'), Char('k')]);
        let (footer, selected) = bar(&app, 70);
        assert!(footer.contains("M task"));
        assert_eq!(selected, "Task");
        assert_eq!(app.mode, Mode::Triage);
        press(&mut app, &[Enter]);
        assert_eq!(app.mode, Mode::Task);
    }

    #[test]
    fn mistyped_names_do_not_switch_and_navigation_clears_the_prefix() {
        let mut app = reader();
        press(
            &mut app,
            &[Char(' '), Char('c'), Char('S'), Char('x'), Tab, Enter],
        );
        let (header, selected) = bar(&app, 70);
        assert!(header.contains("sx?") && selected.is_empty());
        assert_eq!(app.context(), "pilot");
        press(&mut app, &[Backspace]);
        assert_eq!(bar(&app, 70).1, "studio 0M 0T");
        press(&mut app, &[Backspace]);
        assert_eq!(bar(&app, 70).1, "[pilot 0M 0T]");
        press(&mut app, &[Char('x'), Char('j')]);
        let (header, selected) = bar(&app, 70);
        assert!(header.contains("Contexts"));
        assert_eq!(selected, "studio 0M 0T");
        press(&mut app, &[Char('P'), Char(' '), Char('m'), Char('M'), Tab]);
        let (footer, selected) = bar(&app, 70);
        assert!(footer.contains("M mail"));
        assert_eq!(selected, "Mail");
        press(&mut app, &[Esc]);
        assert!(app.bar_cursor.is_none());
        assert_eq!(app.mode, Mode::Triage);
        assert_eq!(app.context(), "pilot");
    }
}
