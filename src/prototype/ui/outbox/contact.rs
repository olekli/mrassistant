//! Preferences are reviewed on the reader's PTY. Editing fields is local.
//! Only a separate confirmation writes preferences, never the draft.
use super::*;
use crate::prototype::{ContactEdit, ContactStyle};
use serde::Deserialize;

const LABELS: [&str; 4] = ["Salutation", "Formality", "Closing", "Signature"];

#[derive(Deserialize)]
struct Preview {
    version: Option<Uuid>,
    style: ContactStyle,
    confirmed: bool,
    evidence: Vec<String>,
}

struct Editor {
    text: String,
    cursor: usize,
}

impl Editor {
    fn insert(&mut self, value: &str) -> Result<()> {
        ensure!(
            value.chars().all(|c| !c.is_control()) && clean(value) == value,
            "Enter one line of plain text"
        );
        ensure!(
            self.text.chars().count() + value.chars().count() <= 120,
            "Use at most 120 characters per field"
        );
        self.text.insert_str(self.cursor, value);
        self.cursor += value.len();
        Ok(())
    }

    fn key(&mut self, key: KeyEvent) -> Result<()> {
        let prev = self.text[..self.cursor]
            .grapheme_indices(true)
            .next_back()
            .map_or(0, |(i, _)| i);
        let next = self.cursor
            + self.text[self.cursor..]
                .graphemes(true)
                .next()
                .map_or(0, str::len);
        let ctrl = key.modifiers == KeyModifiers::CONTROL;
        match key.code {
            Key::Char('u') if ctrl => {
                self.text.clear();
                self.cursor = 0;
            }
            Key::Char('h') if ctrl => self.backspace(prev),
            _ if !KeyModifiers::SHIFT.contains(key.modifiers) => (),
            Key::Home => self.cursor = 0,
            Key::End => self.cursor = self.text.len(),
            Key::Left => self.cursor = prev,
            Key::Right => self.cursor = next,
            Key::Delete => self.text.replace_range(self.cursor..next, ""),
            Key::Backspace => self.backspace(prev),
            Key::Char(c) => self.insert(&c.to_string())?,
            _ => (),
        }
        Ok(())
    }

    fn backspace(&mut self, prev: usize) {
        self.text.replace_range(prev..self.cursor, "");
        self.cursor = prev;
    }

    fn draw(&self, frame: &mut Frame, area: Rect, label: &str) {
        if area.is_empty() {
            return;
        }
        let prompt = format!(" {label}  ");
        let cursor = (prompt.width() + self.text[..self.cursor].width()) as u16;
        let skip = cursor.saturating_sub(area.width - 1);
        let line = Line::from(vec![prompt.fg(theme::LABEL), clean(&self.text).into()]);
        frame.render_widget(Paragraph::new(line).scroll((0, skip)), area);
        frame.set_cursor_position((area.x + (cursor - skip), area.y));
    }
}

enum Mode {
    Review,
    Edit(Editor),
    Forget,
}

pub(super) struct Contact {
    id: Uuid,
    revision: i64,
    context: String,
    preview: Preview,
    style: ContactStyle,
    field: usize,
    mode: Mode,
    reviewed: bool,
}

impl Contact {
    pub(super) fn editing(&self) -> bool {
        matches!(self.mode, Mode::Edit(_))
    }

    fn value(&self, field: usize) -> &str {
        let style = if matches!(self.mode, Mode::Forget) {
            &self.preview.style
        } else {
            &self.style
        };
        match field {
            0 => &style.salutation,
            1 => &style.formality,
            2 => &style.closing,
            _ => &style.signature,
        }
    }

    fn apply_field(&mut self, value: &str) -> Result<()> {
        let value = value.trim();
        match self.field {
            0 => self.style.salutation = value.to_owned(),
            1 => {
                self.style.formality = match value.to_ascii_lowercase().as_str() {
                    "" => String::new(),
                    "du" => "du".to_owned(),
                    "sie" => "Sie".to_owned(),
                    _ => anyhow::bail!("Use du, Sie or an empty field"),
                }
            }
            2 => self.style.closing = value.to_owned(),
            _ => self.style.signature = value.to_owned(),
        }
        self.mode = Mode::Review;
        self.reviewed = false;
        Ok(())
    }

    fn changed(&self) -> bool {
        self.preview.style != self.style
    }

    fn blank(&self) -> bool {
        self.style == ContactStyle::default()
    }
}

impl Outbox {
    pub(super) fn open_contact(&mut self, dir: &Path) -> Result<()> {
        let m = &self.rows[self.selected];
        let reply = m.reply.as_ref().unwrap();
        ensure!(!m.mail.to.is_empty(), "This message has no recipient");
        ensure!(
            !m.mail.from.is_empty(),
            "Choose a sender with f before reviewing preferences"
        );
        let preview: Preview = serde_json::from_value(call(
            dir,
            Request::Contact {
                id: reply.id,
                revision: m.revision,
                context: m.contexts[0].clone(),
            },
        )?)?;
        self.review_contact(preview);
        Ok(())
    }

    fn review_contact(&mut self, preview: Preview) {
        let m = &self.rows[self.selected];
        self.view = View::Contact(Box::new(Contact {
            id: m.reply.as_ref().unwrap().id,
            revision: m.revision,
            context: m.contexts[0].clone(),
            style: preview.style.clone(),
            preview,
            field: 0,
            mode: Mode::Review,
            reviewed: false,
        }));
        self.scroll = 0;
    }

    pub(super) fn paste_contact(&mut self, value: &str) {
        if let View::Contact(c) = &mut self.view
            && let Mode::Edit(editor) = &mut c.mode
        {
            self.notice = editor
                .insert(value)
                .err()
                .map_or(String::new(), |e| e.to_string());
        }
    }

    pub(super) fn contact_key(&mut self, key: KeyEvent) -> Result<Option<ContactEdit>> {
        use Key::Char as C;
        let View::Contact(c) = &mut self.view else {
            return Ok(None);
        };
        let plain = key.modifiers.is_empty();
        if let Mode::Edit(editor) = &mut c.mode {
            let result = match key.code {
                Key::Esc if plain => {
                    c.mode = Mode::Review;
                    Ok(())
                }
                Key::Enter if plain => {
                    let text = editor.text.clone();
                    self.scroll = 0;
                    c.apply_field(&text)
                }
                _ => editor.key(key),
            };
            if let Err(e) = result {
                self.notice = e.to_string();
            }
            return Ok(None);
        }
        if !plain {
            return Ok(None);
        }
        let forget = matches!(c.mode, Mode::Forget);
        match key.code {
            Key::Esc | C('n' | 'q') => {
                if forget {
                    c.mode = Mode::Review;
                    c.reviewed = false;
                    self.scroll = 0;
                } else {
                    self.view = View::Browse;
                    self.scroll = self.saved_scroll;
                }
            }
            Key::PageDown => self.scroll = self.scroll.saturating_add(self.page),
            Key::PageUp => self.scroll = self.scroll.saturating_sub(self.page),
            C('d') if c.preview.confirmed && !forget => {
                c.mode = Mode::Forget;
                self.scroll = 0;
                c.reviewed = false;
            }
            C('y') if forget || !c.preview.confirmed || c.changed() => {
                let m = &self.rows[self.selected];
                ensure!(
                    c.id == m.reply.as_ref().unwrap().id
                        && c.revision == m.revision
                        && m.contexts == [c.context.as_str()],
                    "Draft changed · review it again"
                );
                if !c.reviewed {
                    self.notice = "PgDn to review all fields before confirming".into();
                    return Ok(None);
                }
                if !forget && c.blank() {
                    self.notice = "Fill at least one field before saving".to_owned();
                    return Ok(None);
                }
                let edit = ContactEdit {
                    request_id: Uuid::new_v4(),
                    id: c.id,
                    revision: c.revision,
                    context: c.context.clone(),
                    version: c.preview.version,
                    style: (!forget).then(|| c.style.clone()),
                };
                self.view = View::Browse;
                self.scroll = self.saved_scroll;
                self.generation = None;
                return Ok(Some(edit));
            }
            _ if forget => (),
            C('j') | Key::Down | Key::Tab => c.field = (c.field + 1) % LABELS.len(),
            C('k') | Key::Up => c.field = (c.field + LABELS.len() - 1) % LABELS.len(),
            C('i') | Key::Enter => {
                let text = c.value(c.field).to_owned();
                c.mode = Mode::Edit(Editor {
                    cursor: text.len(),
                    text,
                });
            }
            _ => (),
        }
        Ok(None)
    }

    pub(super) fn draw_contact(&mut self, frame: &mut Frame, main: Rect, info: Rect, footer: Rect) {
        let View::Contact(c) = &mut self.view else {
            return;
        };
        let mono = crossterm::style::Colored::ansi_color_disabled();
        let selection = render::selection(mono);
        let m = &self.rows[self.selected];
        let forget = matches!(c.mode, Mode::Forget);
        let title = if forget {
            "Forget saved preferences?"
        } else if c.blank() {
            "Enter preferences · unsaved"
        } else if c.changed() {
            "Edited preferences · unsaved"
        } else if c.preview.confirmed {
            "Saved contact preferences"
        } else {
            "Suggested preferences · unsaved"
        };
        let mut lines = vec![
            Line::from(title.bold()),
            header("Context", &c.context),
            header("From", &m.mail.from),
            header("To", &m.mail.to),
            Line::default(),
        ];
        for (i, label) in LABELS.iter().enumerate() {
            let value = c.value(i);
            let value = if value.is_empty() {
                "(empty)".dim()
            } else {
                clean(value).into()
            };
            let mut line = Line::from(vec![format!("  {label:<12}").into(), value]);
            if c.field == i && !forget {
                line = line.style(selection);
            }
            lines.push(line);
        }
        if !c.preview.evidence.is_empty() && !forget {
            lines.push(Line::default());
            lines.push(Line::from(clean(&c.preview.evidence.join(" · "))).fg(theme::LABEL));
        }
        let content = Paragraph::new(lines).wrap(Wrap { trim: false });
        self.page = main.height.saturating_sub(1).max(1);
        let max_scroll = content
            .line_count(main.width)
            .saturating_sub(main.height.into());
        self.scroll = self.scroll.min(max_scroll as u16);
        // Long addresses, fields and conflicts can wrap. Require a review
        // through the end of the form before allowing confirmation.
        c.reviewed |= !main.is_empty() && usize::from(self.scroll) >= max_scroll;
        frame.render_widget(content.scroll((self.scroll, 0)), main);
        let keys = match &c.mode {
            Mode::Edit(editor) => {
                if self.notice.is_empty() {
                    editor.draw(frame, info, LABELS[c.field]);
                }
                if c.field == 1 {
                    "Enter apply   du / Sie / empty   Ctrl-u clear   Esc cancel"
                } else {
                    "Enter apply field   Ctrl-u clear   Esc cancel edit"
                }
            }
            Mode::Forget => "y forget preferences   Esc cancel",
            Mode::Review if c.preview.confirmed && !c.changed() => {
                "j/k field   i edit   d forget   Esc back"
            }
            Mode::Review if c.preview.confirmed => {
                "y save changes   i edit   j/k field   d forget   Esc cancel"
            }
            Mode::Review if c.blank() => "i edit   j/k field   Esc cancel",
            Mode::Review => "y save preferences   i edit   j/k field   Esc cancel",
        };
        if !c.editing() && self.notice.is_empty() {
            let hint = if !c.reviewed {
                "PgDn to review remaining fields before confirming"
            } else if max_scroll > 0 {
                "PgUp/Dn scroll · preferences apply to future drafts"
            } else {
                "For future drafts only · this message stays unchanged"
            };
            frame.render_widget(Paragraph::new(hint).fg(theme::LABEL), info);
        }
        frame.render_widget(
            Paragraph::new(theme::hints(keys)).style(if forget {
                selection.bold()
            } else {
                theme::strip()
            }),
            footer,
        );
    }
}

#[cfg(test)]
mod tests {
    use super::super::tests::{render, sample};
    use super::*;
    use Key::Char as C;

    fn preview(version: Option<Uuid>) -> Preview {
        Preview {
            version,
            confirmed: version.is_some(),
            style: ContactStyle {
                salutation: "Hallo Mira,".into(),
                formality: "du".into(),
                closing: "Viele Grüße".into(),
                signature: "Alex".into(),
            },
            evidence: vec!["Prior sent reply".into()],
        }
    }

    fn key(app: &mut Outbox, key: impl Into<KeyEvent>) {
        app.key(Path::new("/unused"), key).unwrap();
    }

    #[test]
    fn slash_is_literal_in_a_contact_field_and_cancels_pending_approval() {
        let mut app = sample();
        app.review_contact(preview(None));
        key(&mut app, C('i'));
        for ch in "//".chars() {
            key(&mut app, C(ch));
        }
        assert!(render(&mut app).contains("Hallo Mira,//"));
        key(&mut app, Key::Esc);
        key(&mut app, C('/'));
        key(&mut app, C('y'));
        assert!(render(&mut app).contains("/ y"));
    }

    #[test]
    fn only_a_separate_confirmation_saves_a_first_suggestion() {
        let mut app = sample();
        assert!(render(&mut app).contains("? More"));
        key(&mut app, C('?'));
        assert!(render(&mut app).contains("p Contact preferences"));
        key(&mut app, Key::Esc);
        app.review_contact(preview(None));
        let screen = render(&mut app);
        for label in [
            "Suggested preferences · unsaved",
            "me@example.test",
            "them@example.test",
            "Hallo Mira,",
            "Viele Grüße",
            "Prior sent reply",
            "y save preferences",
        ] {
            assert!(screen.contains(label), "{label} in {screen}");
        }
        app.paste_contact("y");
        for k in [C('s'), C('d'), Key::Enter, C('y'), Key::Esc] {
            key(&mut app, k);
        }
        assert!(render(&mut app).contains("Suggested preferences"));
        key(&mut app, Key::Esc);
        assert!(matches!(app.view, View::Browse));
        app.review_contact(preview(None));
        render(&mut app);
        let edit = app.contact_key(C('y').into()).unwrap().unwrap();
        assert_eq!(edit.style, Some(preview(None).style));
        assert_eq!(edit.version, None);
        assert_eq!(edit.context, "pilot");
        assert_eq!(edit.id, app.rows[0].reply.as_ref().unwrap().id);
        assert_eq!(edit.revision, app.rows[0].revision);
        assert!(matches!(app.view, View::Browse));
        key(&mut app, C('s'));
        assert!(render(&mut app).contains("y send now"));
    }

    #[test]
    fn edit_unicode_and_formality_then_review_before_saving() {
        let mut app = sample();
        let version = Some(Uuid::new_v4());
        app.review_contact(preview(version));
        let ctrl = |c| KeyEvent::new(C(c), KeyModifiers::CONTROL);
        for text in ["Guten Tag,", "sie", "Mit besten Grüßen", "Alex Müller"] {
            key(&mut app, C('i'));
            key(&mut app, ctrl('u'));
            app.paste_contact("y\nd");
            assert!(app.notice.contains("plain text"));
            app.paste_contact(text);
            key(&mut app, C('ä'));
            key(&mut app, ctrl('h'));
            key(&mut app, Key::Enter);
            key(&mut app, C('j'));
        }
        assert!(render(&mut app).contains("Edited preferences · unsaved"));
        let edit = app.contact_key(C('y').into()).unwrap().unwrap();
        assert_eq!(edit.version, version);
        let style = edit.style.unwrap();
        assert_eq!(style.salutation, "Guten Tag,");
        assert_eq!(style.formality, "Sie");
        assert_eq!(style.closing, "Mit besten Grüßen");
        assert_eq!(style.signature, "Alex Müller");
    }

    #[test]
    fn empty_or_invalid_preferences_never_submit() {
        let mut app = sample();
        let mut empty = preview(None);
        empty.style = ContactStyle::default();
        app.review_contact(empty);
        assert!(render(&mut app).contains("Enter preferences"));
        key(&mut app, C('y'));
        assert!(app.notice.contains("at least one field"));
        key(&mut app, C('j'));
        key(&mut app, C('i'));
        app.paste_contact(&"x".repeat(121));
        assert!(app.notice.contains("120 characters"));
        app.paste_contact("unknown");
        key(&mut app, Key::Enter);
        assert!(app.notice.contains("du, Sie"));
        key(&mut app, Key::Esc);
        assert!(render(&mut app).contains("Enter preferences"));
    }

    #[test]
    fn forget_is_explicit_and_versioned_and_does_not_discard_draft() {
        let mut app = sample();
        let version = Some(Uuid::new_v4());
        app.review_contact(preview(version));
        assert!(render(&mut app).contains("Saved contact preferences"));
        key(&mut app, C('y'));
        key(&mut app, C('d'));
        assert!(render(&mut app).contains("y forget preferences"));
        app.paste_contact("y");
        key(&mut app, Key::Esc);
        assert!(render(&mut app).contains("Saved contact preferences"));
        key(&mut app, C('d'));
        render(&mut app);
        let edit = app.contact_key(C('y').into()).unwrap().unwrap();
        assert_eq!(edit.version, version);
        assert_eq!(edit.style, None);
        assert_eq!(app.rows[0].reply.as_ref().unwrap().state, "ready");
    }

    #[test]
    fn require_sender_and_all_fields_visible_and_reject_stale_confirmation() {
        let mut app = sample();
        let mut suggestion = preview(None);
        suggestion.style.salutation = "長".repeat(120);
        app.review_contact(suggestion);
        assert!(render(&mut app).contains("PgDn to review"));
        key(&mut app, C('y'));
        key(&mut app, Key::PageDown);
        assert!(render(&mut app).contains("Signature"));
        app.rows[0].revision += 1;
        let error = app.contact_key(C('y').into()).unwrap_err();
        assert!(error.to_string().contains("Draft changed"));
        key(&mut app, Key::Esc);
        app.rows[0].mail.from.clear();
        let err = app.key(Path::new("/unused"), C('p')).unwrap_err();
        assert!(err.to_string().contains("Choose a sender"));
    }
}
