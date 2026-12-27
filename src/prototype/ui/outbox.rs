//! Local, context-bound review of outgoing mail on the reader's PTY.
//! Neither the session process nor the model receives confirmation keys.
use super::*;
mod contact;
mod display;
mod notes;

#[derive(Default)]
enum View {
    #[default]
    Browse,
    Search(Box<Input>),
    Help,
    Sender(usize),
    Confirm(DraftEdit),
    Contact(Box<contact::Contact>),
    Directory(Box<notes::Directory>),
    Notes(Box<notes::Review>),
}

#[derive(Default)]
pub(super) struct Outbox {
    context: String,
    preview_only: bool,
    rows: Vec<Message>,
    selected: usize,
    detail: bool,
    query: String,
    motion: vim::Motion,
    viewport: (Rect, bool),
    first_key: bool,
    saved_scroll: u16,
    view: View,
    scroll: u16,
    page: u16,
    recipients: draft::RecipientReview,
    saved_draft: Option<Box<Message>>,
    notice: String,
    error: bool,
    generation: Option<i64>,
    unavailable: Option<String>,
    can_confirm: bool,
}

impl Outbox {
    fn load(&mut self, dir: &Path, context: &str) -> Result<()> {
        // Check before loading so a concurrent edit can at worst cause an
        // extra refresh. A quiet outbox never re-downloads entire mail bodies.
        let current = serde_json::from_value(call(dir, Request::Changes)?)?;
        self.fetch(dir, context, current)
    }

    fn fetch(&mut self, dir: &Path, context: &str, generation: i64) -> Result<()> {
        if self.context == context && self.generation == Some(generation) {
            return Ok(());
        }
        let rows: Vec<Message> = serde_json::from_value(call(
            dir,
            Request::Outbox {
                context: context.to_owned(),
            },
        )?)?;
        self.replace(context, generation, rows)
    }

    fn replace(&mut self, context: &str, generation: i64, rows: Vec<Message>) -> Result<()> {
        ensure!(
            rows.iter()
                .all(|m| !m.ignored && m.contexts == [context] && m.reply.is_some()),
            "Invalid outbox"
        );
        let previous = self
            .rows
            .get(self.selected)
            .map(|m| (&m.mail.id, m.revision));
        self.selected = previous
            .and_then(|(id, _)| rows.iter().position(|m| m.mail.id == *id))
            .unwrap_or(self.selected.min(rows.len().saturating_sub(1)));
        let current_row = rows.get(self.selected).map(|m| (&m.mail.id, m.revision));
        if previous != current_row {
            self.scroll = 0;
            self.motion.clear_detail();
            self.first_key = false;
            if previous.map(|(id, _)| id) != current_row.map(|(id, _)| id) {
                self.detail = false;
            }
        }
        self.rows = rows;
        self.context = context.to_owned();
        self.generation = Some(generation);
        self.unavailable = None;
        Ok(())
    }

    fn pending(&self) -> bool {
        // The Outbox endpoint includes recent history. A sent message
        // remains readable but doesn't compete with Task on first visit.
        self.rows
            .iter()
            .any(|m| m.reply.as_ref().is_some_and(|r| r.state != "sent"))
    }

    fn unavailable(error: &anyhow::Error) -> Self {
        Self {
            unavailable: Some(format!(
                "Outbox unavailable · {}",
                clean(&error.to_string())
            )),
            ..Default::default()
        }
    }

    fn find(&mut self, query: Option<String>, reverse: bool) -> Result<()> {
        if self.detail {
            let Some(m) = self.rows.get(self.selected) else {
                return Ok(());
            };
            let (area, wide) = self.viewport;
            let lines = display::preview_lines(m, area, wide);
            (self.scroll, self.notice) = self.motion.find_lines(lines, area, query, reverse, 1)?;
            return Ok(());
        }
        let current = query.is_none().then_some(self.selected);
        if let Some(query) = query {
            self.query = query;
        }
        ensure!(!self.query.is_empty(), "Use / to search first");
        let hits: Vec<_> = self
            .rows
            .iter()
            .enumerate()
            .filter_map(|(i, m)| {
                let mail = &m.mail;
                let reply = m.reply.as_ref()?;
                [
                    &mail.from,
                    &mail.to,
                    &mail.cc,
                    &mail.subject,
                    &mail.date,
                    &reply.body,
                ]
                .into_iter()
                .chain(&m.issue)
                .chain(&reply.bcc)
                .any(|value| value.to_lowercase().contains(&self.query))
                .then_some(i)
            })
            .collect();
        let i = vim::next_match(&hits, current, reverse, 1)?;
        self.selected = hits[i];
        self.scroll = 0;
        self.notice = format!("Match {} of {}", i + 1, hits.len());
        Ok(())
    }

    fn submit(&mut self, dir: &Path, edit: DraftEdit) -> Result<()> {
        // Leave confirmation before the first I/O. If the receipt is lost,
        // refresh the delivery status before offering any further action.
        let recover = matches!(edit.action.as_str(), "edit" | "cc");
        self.view = if recover {
            View::Confirm(edit.clone())
        } else {
            View::Browse
        };
        self.scroll = 0;
        if !recover {
            self.generation = None;
        }
        let receipt = match edit.action.as_str() {
            "send" => "Send requested · check delivery status",
            "discard" => "Draft discarded",
            "from" => "Sender saved",
            "cc" if edit.cc.as_ref().is_some_and(Vec::is_empty) => "Cc cleared",
            "cc" => "Cc saved",
            _ => "Draft saved",
        };
        self.saved_draft = None;
        if let Err(error) = call(dir, Request::Draft(edit.clone())) {
            if recover {
                self.saved_draft = edit.changed_version(dir, &self.context);
            }
            return Err(error);
        }
        self.view = View::Browse;
        self.generation = None;
        self.notice = receipt.into();
        Ok(())
    }

    fn key(&mut self, dir: &Path, key: impl Into<KeyEvent>) -> Result<()> {
        use Key::Char as C;
        self.notice.clear();
        self.error = false;
        let event = key.into();
        if let View::Search(input) = &mut self.view {
            match event.code {
                Key::Esc => self.view = View::Browse,
                Key::Enter => {
                    let query = input.text().trim().to_lowercase();
                    self.view = View::Browse;
                    if !query.is_empty() {
                        self.find(Some(query), false)?;
                    }
                }
                _ => input.edit_line(event),
            }
            return Ok(());
        }
        let key = event.code;
        let browse = matches!(self.view, View::Browse);
        if key == C('/') && KeyModifiers::SHIFT.contains(event.modifiers) && !self.editing() {
            // Drop any pending confirmation before accepting search text.
            // A query such as /year must never approve a send or discard.
            if !browse {
                self.scroll = self.saved_scroll;
            }
            self.first_key = false;
            self.view = View::Search(Box::new(Input::search_line()));
            return Ok(());
        }
        if matches!(self.view, View::Contact(_)) {
            if let Some(edit) = self.contact_key(event)? {
                let forget = edit.style.is_none();
                call(dir, Request::ContactEdit(edit))?;
                self.notice = if forget {
                    "Preferences forgotten"
                } else {
                    "Preferences saved for future drafts"
                }
                .into();
            }
            return Ok(());
        }
        if matches!(self.view, View::Directory(_)) {
            return self.directory_key(dir, event);
        }
        let first = std::mem::take(&mut self.first_key);
        if first && key != C('g') {
            return Ok(());
        }
        let half_page = event.modifiers == KeyModifiers::CONTROL && matches!(key, C('u' | 'd'));
        let shifted =
            event.modifiers == KeyModifiers::SHIFT && matches!(key, C('G' | '?' | 'N' | 'P' | 'R'));
        if !(event.modifiers.is_empty() || half_page || shifted) {
            return Ok(());
        }
        if matches!(key, Key::Esc | C('q' | 'h'))
            || (!browse && key == C('n'))
            || (matches!(self.view, View::Help) && key == C('?'))
        {
            if browse {
                self.detail = false;
                self.motion.clear_detail();
            } else {
                self.view = View::Browse;
                self.saved_draft = None;
                self.scroll = self.saved_scroll;
            }
            return Ok(());
        }
        if !matches!(self.view, View::Sender(_)) {
            let reading = !browse || self.detail;
            let step = match key {
                C('d' | 'u') if half_page => self.page.div_ceil(2).max(1),
                Key::PageUp | Key::PageDown => self.page,
                Key::Up | Key::Down | C('j' | 'k') if reading => 1,
                _ => 0,
            };
            if step > 0 {
                self.scroll = if matches!(key, Key::PageUp | Key::Up | C('u' | 'k')) {
                    self.scroll.saturating_sub(step)
                } else {
                    self.scroll.saturating_add(step)
                };
                return Ok(());
            }
        }
        if matches!(self.view, View::Help) {
            return Ok(());
        }
        if matches!(self.view, View::Notes(_)) {
            return self.notes_key(dir, key);
        }
        if browse {
            match key {
                C('n' | 'N') => return self.find(None, key == C('N')),
                C('?') => {
                    self.saved_scroll = self.scroll;
                    self.view = View::Help;
                    self.scroll = 0;
                    return Ok(());
                }
                C('r') => {
                    self.generation = None;
                    return Ok(());
                }
                C('R') => return self.open_directory(dir),
                C('g') if !first => {
                    self.first_key = true;
                    return Ok(());
                }
                C('g' | 'G') | Key::Home | Key::End => {
                    let end = matches!(key, C('G') | Key::End);
                    if !self.detail {
                        self.selected = if end {
                            self.rows.len().saturating_sub(1)
                        } else {
                            0
                        };
                    }
                    self.scroll = if end && self.detail { u16::MAX } else { 0 };
                    return Ok(());
                }
                C('s' | 'd' | 'p' | 'P' | 'f') => self.saved_scroll = self.scroll,
                _ => (),
            }
        }
        let Some(m) = self.rows.get(self.selected) else {
            return Ok(());
        };
        let reply = m.reply.as_ref().unwrap();
        let change = |action: &str, body| reply.edit(m, Uuid::new_v4(), action, body);
        let step = |at: usize, n: usize| match key {
            Key::Down | C('j') => (at + 1).min(n.saturating_sub(1)),
            Key::Up | C('k') => at.saturating_sub(1),
            _ => at,
        };
        match (&mut self.view, key) {
            (
                View::Contact(_)
                | View::Help
                | View::Search(_)
                | View::Directory(_)
                | View::Notes(_),
                _,
            ) => unreachable!(),
            (View::Sender(i), Key::Enter) => {
                let edit = change("from", Some(reply.senders[*i].clone()));
                self.submit(dir, edit)?
            }
            (View::Sender(i), _) => *i = step(*i, reply.senders.len()),
            (View::Confirm(edit), Key::Enter) if matches!(edit.action.as_str(), "edit" | "cc") => {
                ensure!(
                    edit.matches_draft(m, reply),
                    "Draft changed · compare the local edit before leaving"
                );
                let edit = edit.clone();
                self.submit(dir, edit)?;
            }
            (View::Confirm(edit), C('y')) if matches!(edit.action.as_str(), "send" | "discard") => {
                ensure!(
                    edit.matches_draft(m, reply),
                    "Draft changed · review it again"
                );
                if let Some(message) = self.recipients.missing(edit) {
                    self.notice = message.into();
                    return Ok(());
                }
                let edit = edit.clone();
                self.submit(dir, edit)?;
            }
            (View::Confirm(_), _) => (),
            (View::Browse, C('P')) if matches!(reply.state.as_str(), "ready" | "sent") => {
                ensure!(!m.mail.to.is_empty(), "This message has no recipient");
                self.open_notes(dir, m.mail.to.clone())?
            }
            (View::Browse, C('p')) if matches!(reply.state.as_str(), "ready" | "sent") => {
                self.open_contact(dir)?
            }
            (View::Browse, C('s' | 'd')) if reply.state == "ready" => {
                let action = if key == C('s') {
                    ensure!(
                        !m.mail.to.is_empty() && reply.senders.contains(&m.mail.from),
                        "Choose a sender with f before sending"
                    );
                    "send"
                } else {
                    "discard"
                };
                self.scroll = 0;
                self.recipients = Default::default();
                self.view = View::Confirm(change(action, None));
            }
            (View::Browse, C('f')) if reply.can_choose_from() => {
                self.view = View::Sender(
                    reply
                        .senders
                        .iter()
                        .position(|s| s == &m.mail.from)
                        .unwrap_or(0),
                );
            }
            (View::Browse, C('c')) if reply.state == "ready" => {
                if let Some(cc) = draft::edit_cc(dir, &m.mail.cc, None)? {
                    self.submit(
                        dir,
                        DraftEdit {
                            cc: Some(cc),
                            ..change("cc", None)
                        },
                    )?;
                } else {
                    self.notice = "Cc unchanged".into();
                }
            }
            (View::Browse, C('i')) if reply.state == "ready" => {
                let body = draft::edit_body(dir, &reply.body)?;
                if body != reply.body {
                    self.submit(dir, change("edit", Some(body)))?;
                }
            }
            (View::Browse, C('l') | Key::Enter) => {
                self.detail = key == C('l') || !self.detail;
                self.motion.clear_detail();
            }
            (View::Browse, _) => {
                let next = step(self.selected, self.rows.len());
                if next != self.selected {
                    self.selected = next;
                    self.scroll = 0;
                }
            }
        }
        Ok(())
    }

    fn editing(&self) -> bool {
        matches!(&self.view, View::Contact(c) if c.editing())
            || matches!(&self.view, View::Directory(d) if d.address.is_some())
    }

    fn paste(&mut self, value: &str) {
        if let View::Directory(d) = &mut self.view
            && let Some(input) = &mut d.address
        {
            input.insert(&clean(value));
        } else {
            self.paste_contact(value);
        }
    }

    fn holds_edit(&self) -> bool {
        matches!(&self.view,View::Confirm(edit) if matches!(edit.action.as_str(),"edit"|"cc"))
            || matches!(self.view, View::Notes(_))
    }

    fn opens_editor(&self, key: Key) -> bool {
        use Key::Char as C;
        match (&self.view, key) {
            (View::Directory(_), Key::Enter) | (View::Notes(_), C('e')) => true,
            (View::Browse, C('i' | 'c' | 'P')) => self
                .rows
                .get(self.selected)
                .and_then(|m| m.reply.as_ref())
                .is_some_and(|r| r.state == "ready" || key == C('P') && r.state == "sent"),
            _ => false,
        }
    }

    fn draw(&mut self, frame: &mut Frame, context: &str) {
        let mono = crossterm::style::Colored::ansi_color_disabled();
        self.content(frame, frame.area(), Some(context), mono);
        theme::finish(frame, mono);
    }
}

impl App {
    pub(super) fn outbox_reset(&mut self) {
        *self.outbox.get_mut() = Outbox::default();
    }

    pub(super) fn check_outbox(&mut self, dir: &Path) -> bool {
        // The archive omits unlinked session drafts. The live status can
        // still rule out pending mail across all contexts without another
        // round trip. A missing status field means we need to ask.
        if let Some(replies) = self
            .state
            .status
            .live
            .as_ref()
            .and_then(|live| live.get("replies"))
            && (replies.is_null()
                || replies.as_object().is_some_and(|states| {
                    states.iter().all(|(state, n)| state == "sent" || n == 0)
                }))
        {
            return false;
        }
        self.outbox_load(dir).unwrap_or_else(|error| {
            self.notice = format!("Cannot check Outbox · {error}");
            self.notice_error = true;
            false
        })
    }

    pub(super) fn outbox_load(&mut self, dir: &Path) -> Result<bool> {
        let context = self.context().to_owned();
        let outbox = self.outbox.get_mut();
        if outbox.context != context {
            *outbox = Outbox::default();
        }
        // A review is bound to the displayed revision. Never replace the
        // envelope underneath the reader, even if a refresh was requested.
        if matches!(outbox.view, View::Browse) {
            let result = if let Some(page) = &self.state.page
                && !self.state.slack_preview
            {
                outbox.fetch(dir, &context, page.generation)
            } else {
                outbox.preview_only = true;
                let rows = self
                    .state
                    .messages
                    .iter()
                    .filter(|m| !m.ignored && m.contexts == [context.as_str()] && m.reply.is_some())
                    .cloned()
                    .collect();
                outbox.replace(&context, 0, rows)
            };
            if let Err(error) = result {
                *outbox = Outbox::unavailable(&error);
                return Err(error);
            }
        }
        Ok(outbox.pending())
    }

    pub(super) fn outbox_busy(&self) -> bool {
        !matches!(self.outbox.borrow().view, View::Browse)
    }

    pub(super) fn outbox_editing(&self) -> bool {
        self.outbox.borrow().editing()
    }

    pub(super) fn outbox_detail(&self) -> bool {
        self.outbox.borrow().detail
    }

    pub(super) fn outbox_cancel(&mut self) {
        let outbox = self.outbox.get_mut();
        if !matches!(outbox.view, View::Browse) {
            outbox.view = View::Browse;
            outbox.scroll = outbox.saved_scroll;
            outbox.recipients = Default::default();
            outbox.notice.clear();
        }
        outbox.can_confirm = false;
        outbox.first_key = false;
    }

    pub(super) fn outbox_paste(&mut self, value: &str) {
        // Pasted text must never be treated as confirmation keys.
        self.outbox.get_mut().paste(value);
    }

    pub(super) fn outbox_find(&mut self, query: String) -> Result<()> {
        let outbox = self.outbox.get_mut();
        outbox.first_key = false;
        outbox.notice.clear();
        if !query.is_empty() {
            outbox.find(Some(query), false)?;
        }
        Ok(())
    }

    pub(super) fn outbox_key(&mut self, dir: &Path, key: KeyEvent) -> Result<()> {
        use Key::Char as C;
        if key.code == C('c') && key.modifiers == KeyModifiers::CONTROL {
            self.outbox_cancel();
            return Ok(());
        }
        let plain = KeyModifiers::SHIFT.contains(key.modifiers);
        if key.code == C('/') && plain && !self.outbox_editing() {
            self.outbox_cancel();
            self.start_search(false);
            return Ok(());
        }
        let context = &self.state.policies[self.context_index].name;
        let editing = self.outbox_editing();
        let outbox = self.outbox.get_mut();
        ensure!(
            outbox.rows.is_empty() || &outbox.context == context,
            "Outbox context changed"
        );
        if key.code == C('y')
            && !outbox.can_confirm
            && !editing
            && matches!(
                outbox.view,
                View::Confirm(_) | View::Contact(_) | View::Notes(_)
            )
        {
            outbox.notice = "Enlarge the terminal to confirm".into();
            return Ok(());
        }
        if plain
            && (outbox.opens_editor(key.code)
                || (matches!(outbox.view, View::Browse)
                    && matches!(key.code, C('s' | 'd' | 'p' | 'P' | 'R' | 'f' | 'c' | 'i'))))
        {
            ensure!(!self.disconnected, "Reconnect before editing");
            ensure!(
                self.state.page.is_some() && !self.state.slack_preview,
                "Outbox preview is read-only"
            );
            self.redraw |= outbox.opens_editor(key.code);
        }
        let was_loaded = outbox.generation.is_some();
        let result = outbox.key(dir, key);
        outbox.can_confirm = false;
        let refresh = outbox.generation.is_none() && (was_loaded || key.code == C('r'));
        if let Err(error) = &result {
            if outbox.holds_edit() {
                outbox.notice = error.to_string();
                outbox.error = true;
            } else {
                self.outbox_cancel();
            }
        }
        // Never repeat send or discard after an uncertain receipt. An unsaved
        // edit stays in the review pane until explicitly retried or abandoned.
        if refresh {
            self.refresh(dir);
        }
        result
    }

    pub(super) fn outbox_draw(&self, frame: &mut Frame, main: Rect) {
        self.outbox.borrow_mut().list(frame, main, self.monochrome);
    }

    pub(super) fn outbox_overlay(&self, frame: &mut Frame, area: Rect) {
        self.outbox
            .borrow_mut()
            .content(frame, area, None, self.monochrome);
    }

    pub(super) fn outbox_footer(&self, frame: &mut Frame, info: Rect, footer: Rect) {
        let outbox = self.outbox.borrow();
        let hint = if !self.notice.is_empty() {
            clean(&self.notice).fg(if self.notice_error {
                theme::ERROR
            } else {
                theme::QUIET
            })
        } else if self.disconnected {
            "Outbox unavailable · r to refresh".fg(theme::ERROR)
        } else {
            clean(&outbox.notice).fg(theme::QUIET)
        };
        frame.render_widget(Paragraph::new(hint), info);
        frame.render_widget(
            Paragraph::new(outbox.shortcuts(footer.width.into(), false)),
            footer,
        );
    }
}

pub(in super::super) fn run(dir: &Path, context: &str) -> Result<()> {
    ensure!(
        io::stdin().is_terminal() && io::stdout().is_terminal(),
        "Open the outbox in a terminal"
    );
    let mut terminal = ratatui::try_init()?;
    let _guard = Restore;
    crossterm::execute!(io::stdout(), EnableBracketedPaste)?;
    let mut app = Outbox::default();
    // Paint the navigation and black reading area before the first round trip.
    terminal.draw(|frame| {
        app.draw(frame, context);
        theme::terminal_colors(frame);
    })?;
    let mut next = Instant::now();
    loop {
        // Freeze the exact revision during selection, editing or confirmation.
        if Instant::now() >= next && matches!(app.view, View::Browse) {
            if let Err(e) = app.load(dir, context) {
                app = Outbox::unavailable(&e);
            }
            next = Instant::now() + Duration::from_secs(3);
        }
        let size = terminal
            .draw(|frame| {
                app.draw(frame, context);
                theme::terminal_colors(frame);
            })?
            .area;
        if matches!(app.view, View::Browse)
            && !event::poll(next.saturating_duration_since(Instant::now()))?
        {
            continue;
        }
        let key = match event::read()? {
            Event::Key(key) => key,
            Event::Paste(value) => {
                if let View::Search(input) = &mut app.view {
                    input.insert(&clean(&value));
                } else {
                    app.paste(&value);
                }
                continue;
            }
            _ => continue,
        };
        if key.kind != KeyEventKind::Press {
            continue;
        }
        if key.code == Key::Char('c') && key.modifiers == KeyModifiers::CONTROL {
            if matches!(app.view, View::Search(_)) {
                app.view = View::Browse;
                continue;
            }
            return Ok(());
        }
        if key.modifiers.is_empty()
            && matches!(key.code, Key::Esc | Key::Char('q'))
            && matches!(app.view, View::Browse)
            && !app.detail
            && !app.first_key
        {
            return Ok(());
        }
        if key.code == Key::Char('y')
            && (size.width < 28 || size.height < 10)
            && !matches!(app.view, View::Search(_))
            && !app.editing()
        {
            app.notice = "Enlarge the terminal to confirm".into();
            continue;
        }
        let editing = app.opens_editor(key.code);
        if let Err(e) = app.key(dir, key) {
            if !app.holds_edit() {
                app.view = View::Browse;
                app.generation = None;
            }
            app.notice = e.to_string();
            app.error = true;
        }
        if editing {
            terminal.clear()?;
        }
        if app.generation.is_none() {
            next = Instant::now();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use ratatui::{Terminal, backend::TestBackend};

    #[test]
    fn lost_edit_receipt_preserves_local_text_and_original_request() {
        let dir = tempfile::tempdir().unwrap();
        let mut outbox = sample();
        let m = &outbox.rows[outbox.selected];
        let id = Uuid::new_v4();
        let edit =
            m.reply
                .as_ref()
                .unwrap()
                .edit(m, id, "edit", Some("keep this unsaved text".into()));
        assert!(outbox.submit(dir.path(), edit).is_err());
        assert!(render(&mut outbox).contains("keep this unsaved text"));
        outbox.key(dir.path(), Key::Char('y')).unwrap();
        assert!(outbox.key(dir.path(), Key::Enter).is_err());
        assert!(matches!(&outbox.view, View::Confirm(edit) if edit.request_id==id));
        outbox.key(dir.path(), Key::Esc).unwrap();
        assert!(!outbox.holds_edit());
    }

    pub(super) fn sample() -> Outbox {
        let mut m = display_tests::reader().state.messages.remove(0);
        m.mail.from = "me@example.test".into();
        m.mail.to = "them@example.test".into();
        m.reply = Some(Reply {
            id: Uuid::new_v4(),
            source: String::new(),
            state: "ready".into(),
            body: "First line\n".repeat(20) + "Last line",
            problem: None,
            bcc: None,
            senders: vec![m.mail.from.clone(), "other@example.test".into()],
        });
        Outbox {
            context: "pilot".into(),
            rows: vec![m],
            ..Default::default()
        }
    }

    pub(super) fn render(app: &mut Outbox) -> String {
        screen(app, 72, 14).concat()
    }

    fn screen(app: &mut Outbox, width: u16, height: u16) -> Vec<String> {
        let mut terminal = Terminal::new(TestBackend::new(width, height)).unwrap();
        terminal.draw(|frame| app.draw(frame, "pilot")).unwrap();
        terminal
            .backend()
            .buffer()
            .content()
            .chunks(usize::from(width))
            .map(|row| row.iter().map(|c| c.symbol()).collect())
            .collect()
    }

    #[test]
    fn mail_layout_keeps_the_reader_and_footer_separate() {
        let mut app = sample();
        app.rows[0].reply.as_mut().unwrap().body = "x".repeat(3000);
        let wide = screen(&mut app, 128, 33);
        assert!(wide[0].contains("[pilot]") && wide[0].contains("Outbox"));
        assert!(wide[2].starts_with('▌') && wide[2].contains("them@example.test"));
        let divider = wide
            .iter()
            .position(|line| line.contains("Outbox  1/1"))
            .unwrap();
        assert!(divider >= 9 && wide[divider - 1].trim().is_empty());
        assert!(wide[divider + 2].contains("From:") && wide[divider + 2].contains("Delivery"));
        assert!(wide[divider + 3].contains('│'));
        let body = wide.iter().find(|line| line.starts_with('x')).unwrap();
        assert_eq!(body.chars().take_while(|c| *c == 'x').count(), 84);
        assert!(wide[30].trim().is_empty() && wide[31].trim().is_empty());
        assert!(wide[32].contains("s Review send") && wide[32].contains("? More"));

        let narrow = screen(&mut app, 40, 16);
        assert!(
            narrow
                .iter()
                .any(|line| line.contains("Outbox  1/1") && line.contains("Draft"))
        );
        assert!(!narrow.iter().skip(1).any(|line| line.contains('│')));
        assert!(narrow[14].trim().is_empty() && narrow[15].contains("? More"));
    }

    fn embedded() -> App {
        let mut app = display_tests::reader();
        app.mode = Mode::Outbox;
        app.workspace = true;
        app.state.page = Some(Default::default());
        app.outbox
            .get_mut()
            .replace("pilot", 0, sample().rows)
            .unwrap();
        app
    }

    fn workspace(app: &App, width: u16, height: u16) -> String {
        display_tests::render_size(app, width, height)
            .content()
            .iter()
            .map(|cell| cell.symbol())
            .collect()
    }

    #[test]
    fn embedded_review_keeps_the_reader_bars_and_requires_a_visible_confirmation() {
        let mut app = embedded();
        let dir = Path::new("/unused");
        let list = workspace(&app, 120, 32);
        assert!(list.contains("Outbox  1/1") && list.contains("them@example.test"));
        assert!(!list.contains("Esc Close") && !list.contains("Context   │"));
        app.key(dir, Key::Char('s').into()).unwrap();
        let review = workspace(&app, 120, 32);
        assert!(review.contains("Outbox · Review send") && review.contains("y send now"));
        assert!(!review.contains("Context   │"));
        workspace(&app, 20, 7);
        app.key(dir, Key::Char('y').into()).unwrap();
        assert!(app.outbox_busy());
        assert!(workspace(&app, 120, 32).contains("Enlarge the terminal"));
        app.outbox_paste("y");
        assert!(app.outbox_busy());
        app.key(dir, KeyEvent::new(Key::Char('c'), KeyModifiers::CONTROL))
            .unwrap();
        assert!(!app.outbox_busy());
    }

    #[test]
    fn outbox_snapshot_and_approval_are_bound_to_the_same_context_and_revision() {
        let mut app = embedded();
        let dir = Path::new("/unused");
        // An unchanged generation needs no socket. A refresh during a review
        // does not replace the message being approved, even on a new generation.
        assert!(app.outbox_load(dir).unwrap());
        app.key(dir, Key::Char('d').into()).unwrap();
        app.state.page.as_mut().unwrap().generation += 1;
        assert!(app.outbox_load(dir).unwrap());
        assert!(workspace(&app, 120, 32).contains("y discard draft"));
        app.change_context(1).unwrap();
        assert!(!app.outbox_busy() && app.outbox.borrow().rows.is_empty());
        assert!(app.outbox_load(dir).is_err());
        let next = workspace(&app, 120, 32);
        assert!(!next.contains("them@example.test") && !next.contains("discard draft"));
        assert!(next.contains("Outbox unavailable"));
    }

    #[test]
    fn first_visit_skips_remote_history_when_only_sent_mail_exists() {
        let dir = Path::new("/nonexistent-pilot");
        for replies in [serde_json::Value::Null, serde_json::json!({"sent": 5})] {
            let mut app = display_tests::reader();
            app.state.page = Some(Default::default());
            app.state.status.live = Some(serde_json::json!({"replies": replies}));
            app.choose_context(dir, 1).unwrap();
            assert_eq!(app.mode, Mode::Task);
            assert!(app.notice.is_empty() && app.outbox.borrow().unavailable.is_none());
        }
    }

    #[test]
    fn fixture_outbox_is_read_only_and_sent_history_does_not_trigger_fallback() {
        let mut app = display_tests::reader();
        app.mode = Mode::Outbox;
        let dir = Path::new("/unused");
        app.state.messages.extend(sample().rows);
        assert!(app.outbox_load(dir).unwrap());
        assert!(app.outbox_key(dir, Key::Char('s').into()).is_err());
        assert!(app.outbox_key(dir, Key::Char('R').into()).is_err());
        assert!(
            app.outbox_key(dir, KeyEvent::new(Key::Char('P'), KeyModifiers::SHIFT))
                .is_err()
        );
        assert!(!app.outbox_busy());
        app.state
            .messages
            .last_mut()
            .unwrap()
            .reply
            .as_mut()
            .unwrap()
            .state = "sent".into();
        assert!(!app.outbox_load(dir).unwrap());
        assert!(workspace(&app, 120, 32).contains("Accepted by SMTP"));
    }

    #[test]
    fn reader_and_shortcuts_preserve_selection_and_scroll() {
        use Key::Char as C;
        let mut app = sample();
        app.rows.extend(sample().rows);
        let dir = Path::new("/unused");
        app.key(dir, C('G')).unwrap();
        assert_eq!(app.selected, 1);
        for key in [C('g'), C('g')] {
            app.key(dir, key).unwrap();
        }
        assert_eq!(app.selected, 0);
        for key in [C('j'), C('l'), C('j'), C('j'), C('k')] {
            app.key(dir, key).unwrap();
        }
        assert!(render(&mut app).contains("Message  2/2"));
        assert_eq!(app.scroll, 1);
        app.key(dir, KeyEvent::new(C('d'), KeyModifiers::CONTROL))
            .unwrap();
        assert!(app.scroll > 1 && matches!(app.view, View::Browse));
        app.key(dir, KeyEvent::new(C('u'), KeyModifiers::CONTROL))
            .unwrap();
        assert_eq!(app.scroll, 1);
        for key in [C('?'), C('s'), C('y'), C('j')] {
            app.key(dir, key).unwrap();
        }
        assert!(matches!(app.view, View::Help));
        for key in [Key::Esc, C('s'), Key::Esc, C('g'), Key::Esc] {
            app.key(dir, key).unwrap();
        }
        assert!(app.detail && matches!(app.view, View::Browse));
        assert_eq!(app.scroll, 1);
        for key in [C('h'), Key::Enter, Key::Esc] {
            app.key(dir, key).unwrap();
        }
        assert!(!app.detail && app.selected == 1);
        app.key(dir, Key::Up).unwrap();
        assert_eq!((app.selected, app.scroll), (0, 0));
    }

    #[test]
    fn outbox_search_finds_drafts_then_scrolls_only_the_open_message() {
        use Key::Char as C;
        let mut app = sample();
        app.rows.extend(sample().rows);
        app.rows.extend(sample().rows);
        app.rows[1].mail.subject = "Réunion 1/2".into();
        app.rows[2]
            .reply
            .as_mut()
            .unwrap()
            .body
            .push_str("Réunion 1/2");
        let dir = Path::new("/unused");
        for ch in "/RÉunIon 1/2".chars() {
            app.key(dir, C(ch)).unwrap();
        }
        assert!(render(&mut app).contains("Find in Outbox"));
        app.key(dir, Key::Enter).unwrap();
        assert_eq!((app.selected, app.notice.as_str()), (1, "Match 1 of 2"));
        app.key(dir, C('n')).unwrap();
        assert_eq!(app.selected, 2);
        app.key(dir, C('N')).unwrap();
        assert_eq!(app.selected, 1);
        app.key(dir, C('l')).unwrap();
        for ch in "/last line".chars() {
            app.key(dir, C(ch)).unwrap();
        }
        assert!(render(&mut app).contains("Find in message"));
        app.key(dir, Key::Enter).unwrap();
        let text = render(&mut app);
        assert!(app.detail && app.scroll > 0 && text.contains("Last line"));
        assert_eq!((app.selected, app.notice.as_str()), (1, "Match 1 of 1"));
    }

    #[test]
    fn embedded_search_cancels_confirmation_and_uses_the_reader_for_global_search() {
        let mut app = embedded();
        let dir = Path::new("/unused");
        for action in ['s', 'd'] {
            app.key(dir, Key::Char(action).into()).unwrap();
            assert!(app.outbox_busy());
            for ch in "/ys".chars() {
                app.key(dir, Key::Char(ch).into()).unwrap();
            }
            assert!(!app.outbox_busy());
            assert_eq!(app.input.as_ref().unwrap().text(), "ys");
            app.key(dir, Key::Esc.into()).unwrap();
        }
        for ch in "/them".chars() {
            app.key(dir, Key::Char(ch).into()).unwrap();
        }
        app.key(dir, Key::Enter.into()).unwrap();
        assert!(workspace(&app, 120, 32).contains("Match 1 of 1"));
        for ch in "//desk".chars() {
            app.key(dir, Key::Char(ch).into()).unwrap();
        }
        let input = app.input.as_ref().unwrap();
        assert!(input.spotlight.is_some() && input.text() == "desk");
    }

    #[test]
    fn standalone_search_treats_confirmation_keys_as_text() {
        let mut app = sample();
        let dir = Path::new("/unused");
        for action in ['s', 'd'] {
            app.key(dir, Key::Char(action)).unwrap();
            for ch in "/sy/dqi".chars() {
                app.key(dir, Key::Char(ch)).unwrap();
            }
            assert!(render(&mut app).contains("/ sy/dqi"));
            app.key(dir, Key::Esc).unwrap();
            assert!(matches!(app.view, View::Browse));
        }
    }

    #[test]
    fn even_a_single_to_address_must_be_visible_before_sending() {
        let mut app = sample();
        let dir = Path::new("/unused");
        let m = &mut app.rows[0];
        m.mail.from = format!("{} <me@example.test>", "Long name ".repeat(26));
        m.reply.as_mut().unwrap().senders = vec![m.mail.from.clone()];
        app.key(dir, Key::Char('s')).unwrap();
        let first = screen(&mut app, 40, 12);
        assert!(first.last().unwrap().contains("PgDn review To"));
        app.key(dir, Key::Char('y')).unwrap();
        assert!(app.notice.contains("review the recipient"));
        app.key(dir, Key::PageDown).unwrap();
        let next = screen(&mut app, 40, 12);
        assert!(next.concat().contains("them@example.test"));
        assert!(next.last().unwrap().contains("y send now"));
    }

    #[test]
    fn review_pins_revision_and_shows_all_fields_and_scrollable_body() {
        let mut app = sample();
        let dir = Path::new("/unused");
        app.key(dir, Key::Char('s')).unwrap();
        let screen = render(&mut app);
        for expected in [
            "pilot",
            "me@example.test",
            "them@example.test",
            "Desk delivery",
            "First line",
            "y send now",
        ] {
            assert!(screen.contains(expected), "{expected} in {screen}");
        }
        app.key(dir, Key::PageDown).unwrap();
        app.key(dir, Key::PageDown).unwrap();
        assert!(render(&mut app).contains("Last line"));
        app.key(dir, Key::Enter).unwrap();
        assert!(matches!(app.view, View::Confirm(_)));
        app.rows[0].revision += 1;
        let error = app.key(dir, Key::Char('y')).unwrap_err();
        assert!(error.to_string().contains("Draft changed"));
    }

    #[test]
    fn copies_pin_the_visible_recipients_and_require_scrolling_before_send() {
        let mut app = sample();
        let dir = Path::new("/unused");
        let cc: Vec<String> = (0..20)
            .map(|i| format!("long-name-{i}@department.example.test"))
            .collect();
        app.rows[0].mail.cc = cc.join(", ");
        app.key(dir, Key::Char('s')).unwrap();
        let screen = render(&mut app);
        assert!(screen.contains(&cc[0]) && screen.contains("PgDn review Cc"));
        assert!(!screen.contains(&cc[19]));
        app.key(dir, Key::Char('y')).unwrap();
        assert!(app.notice.contains("review all Cc"));
        let View::Confirm(edit) = &app.view else {
            panic!()
        };
        assert_eq!(edit.cc.as_ref(), Some(&cc));
        for _ in 0..2 {
            app.key(dir, Key::PageDown).unwrap();
            render(&mut app);
        }
        let screen = render(&mut app);
        assert!(
            screen.contains(&cc[19]) && screen.contains("y send now"),
            "{screen}"
        );
        app.key(dir, Key::Esc).unwrap();
        app.key(dir, Key::Char('s')).unwrap();
        assert!(render(&mut app).contains("PgDn review Cc"));
    }

    #[test]
    fn auto_bcc_is_visible_and_pinned_only_on_send_in_outbox() {
        let mut app = sample();
        let dir = Path::new("/unused");
        let address = "archive@example.test";
        assert!(!render(&mut app).contains("Auto Bcc"));
        app.rows[0].reply.as_mut().unwrap().bcc = Some(address.into());
        let preview = render(&mut app);
        assert!(preview.contains("Auto Bcc:") && preview.contains(address));
        app.key(dir, Key::Char('d')).unwrap();
        let View::Confirm(edit) = &app.view else {
            panic!()
        };
        assert!(edit.bcc.is_none());
        app.key(dir, Key::Esc).unwrap();

        app.rows[0].mail.cc = (0..12)
            .map(|i| format!("long-name-{i}@department.example.test"))
            .collect::<Vec<_>>()
            .join(", ");
        app.key(dir, Key::Char('s')).unwrap();
        let View::Confirm(edit) = &app.view else {
            panic!()
        };
        assert_eq!(edit.bcc.as_deref(), Some(address));
        assert_eq!(edit.cc.as_ref().unwrap().len(), 12);
        let first = render(&mut app);
        assert!(first.contains("PgDn review Bcc") && !first.contains(address));
        app.key(dir, Key::Char('y')).unwrap();
        assert!(app.notice.contains("including Bcc"));
        app.key(dir, Key::PageDown).unwrap();
        let next = render(&mut app);
        assert!(next.contains(address) && next.contains("y send now"));
        app.rows[0].reply.as_mut().unwrap().bcc = None;
        let error = app.key(dir, Key::Char('y')).unwrap_err();
        assert!(error.to_string().contains("Draft changed"));
    }

    #[test]
    fn choose_sender_before_review_and_never_resubmit_sent_mail() {
        let mut app = sample();
        let dir = Path::new("/unused");
        app.rows[0].mail.from.clear();
        assert!(app.key(dir, Key::Char('s')).is_err());
        app.key(dir, Key::Char('f')).unwrap();
        app.key(dir, Key::Char('j')).unwrap();
        assert!(matches!(app.view, View::Sender(1)));
        assert!(render(&mut app).contains("other@example.test"));
        app.key(dir, Key::Esc).unwrap();
        app.key(dir, Key::Char('d')).unwrap();
        assert!(render(&mut app).contains("y discard draft"));
        app.key(dir, Key::Esc).unwrap();
        let m = &mut app.rows[0];
        m.mail.from = "me@example.test".into();
        m.reply.as_mut().unwrap().state = "sent".into();
        for key in ['i', 'f', 's', 'd', 'c', 'y'] {
            app.key(dir, Key::Char(key)).unwrap();
            assert!(matches!(app.view, View::Browse));
        }
    }
}
