//! Recipient notes belong to the context and To address, independent of From.
use super::*;
use crate::prototype::RecipientNotesEdit;
use Key::Char as C;
use serde::Deserialize;

const TEMPLATE: &str = "## Relationship\n\n\n## Tone and style\n\n";

#[derive(Deserialize)]
struct Entry {
    recipient: String,
    pending: bool,
}

#[derive(Default)]
pub(super) struct Directory {
    entries: Vec<Entry>,
    selected: usize,
    pub(super) address: Option<Input>,
}

impl Directory {
    pub(super) fn draw(
        &self,
        frame: &mut Frame,
        main: Rect,
        info: Rect,
        mono: bool,
    ) -> Line<'static> {
        if self.entries.is_empty() {
            frame.render_widget(
                Paragraph::new("No recipient files yet. Press a to add one."),
                render::inset(main),
            );
        } else {
            let rows = self.entries.iter().map(|entry| {
                let badge = if entry.pending {
                    "Model suggestion  ".fg(theme::WHEN)
                } else {
                    "Saved             ".fg(theme::LABEL)
                };
                Line::from(vec![badge, clean(&entry.recipient).into()])
            });
            render::draw_index(
                mono,
                frame,
                main,
                List::new(rows),
                Some(self.selected),
                true,
            );
        }
        if let Some(input) = &self.address {
            input.render(frame, info);
            theme::hints("Recipient email   Enter open   Esc cancel")
        } else {
            theme::hints("j/k move   Enter open   a add recipient   Esc back")
        }
    }
}

#[derive(Clone, Deserialize)]
struct Notes {
    context: String,
    recipient: String,
    version: Option<Uuid>,
    text: String,
    proposal: Option<String>,
    proposal_version: Option<Uuid>,
}

impl Notes {
    fn initial(&self) -> &str {
        if self.version.is_none() {
            TEMPLATE
        } else {
            &self.text
        }
    }
}

#[derive(Clone)]
pub(super) struct Review {
    notes: Notes,
    current: Option<Notes>,
    request_id: Uuid,
    text: String,
    from_message: bool,
    rejecting: bool,
    pub(super) reviewed: bool,
}

impl Review {
    pub(super) fn proposed(&self) -> bool {
        self.notes.proposal.is_some()
    }

    pub(super) fn lines(&self) -> Vec<Line<'static>> {
        let mut lines = vec![
            header("Context", &self.notes.context),
            header("To", &self.notes.recipient),
            Line::default(),
        ];
        if let Some(saved) = &self.current {
            lines.push(Line::from("Current saved notes".fg(theme::LABEL).bold()));
            if saved.version.is_some() {
                lines.extend(saved.text.lines().map(|line| Line::from(clean(line))));
            } else {
                lines.push(Line::from("(none)".fg(theme::QUIET)));
            }
            if let Some(proposal) = &saved.proposal {
                lines.push(Line::from("Current suggestion".fg(theme::LABEL).bold()));
                lines.extend(proposal.lines().map(|line| Line::from(clean(line))));
            }
            lines.push(Line::default());
        }
        if self.rejecting {
            lines.push(Line::from(
                "Reject the model suggestion? Saved notes stay unchanged.".fg(theme::ERROR),
            ));
            return lines;
        }
        if self.current.is_some() {
            lines.push(Line::from("Your local edit".fg(theme::WHEN).bold()));
        } else if let Some(proposal) = &self.notes.proposal {
            lines.push(Line::from("Current notes".fg(theme::LABEL).bold()));
            if self.notes.version.is_none() {
                lines.push(Line::from("(none)".fg(theme::QUIET)));
            } else {
                lines.extend(self.notes.text.lines().map(|line| Line::from(clean(line))));
            }
            lines.push(Line::default());
            let title = if &self.text == proposal {
                "Model suggestion · unsaved"
            } else {
                "Edited model suggestion · unsaved"
            };
            lines.push(Line::from(title.fg(theme::WHEN).bold()));
        }
        if self.text.is_empty() {
            lines.push(Line::from(
                "Clear the saved relationship and tone notes?".fg(theme::ERROR),
            ));
        } else {
            lines.extend(self.text.lines().map(|line| Line::from(clean(line))));
        }
        lines
    }

    pub(super) fn keys(&self) -> &'static str {
        if !self.reviewed {
            "PgDn review notes   Esc cancel"
        } else if self.rejecting {
            "y reject suggestion   Esc cancel"
        } else if self.text.is_empty() {
            "y clear notes   Esc cancel"
        } else if self.proposed() {
            "y save notes   e edit   d reject   Esc later"
        } else {
            "y save notes   Esc cancel   j/k scroll"
        }
    }

    fn change(&mut self, text: String) {
        self.request_id = Uuid::new_v4();
        self.text = if text.trim().is_empty() {
            String::new()
        } else {
            text
        };
        self.reviewed = false;
    }
}

impl Outbox {
    pub(super) fn open_directory(&mut self, dir: &Path) -> Result<()> {
        let entries = serde_json::from_value(call(
            dir,
            Request::RecipientDirectory {
                context: self.context.clone(),
            },
        )?)?;
        self.saved_scroll = self.scroll;
        self.view = View::Directory(Box::new(Directory {
            entries,
            ..Default::default()
        }));
        Ok(())
    }

    pub(super) fn directory_key(&mut self, dir: &Path, event: KeyEvent) -> Result<()> {
        let View::Directory(directory) = &mut self.view else {
            return Ok(());
        };
        let recipient = if let Some(input) = &mut directory.address {
            match event.code {
                Key::Esc => {
                    directory.address = None;
                    return Ok(());
                }
                Key::Enter => {
                    let address = input.text().trim();
                    let Some(address) =
                        mail::mailbox(address).filter(|_| !address.contains(['<', '>']))
                    else {
                        self.notice = "Enter one email address".into();
                        return Ok(());
                    };
                    address
                }
                _ => {
                    input.edit_line(event);
                    return Ok(());
                }
            }
        } else {
            match event.code {
                Key::Esc | C('h' | 'q') => self.view = View::Browse,
                C('k') | Key::Up => directory.selected = directory.selected.saturating_sub(1),
                C('j') | Key::Down => {
                    directory.selected =
                        (directory.selected + 1).min(directory.entries.len().saturating_sub(1))
                }
                Key::Enter if !directory.entries.is_empty() => {
                    let address = directory.entries[directory.selected].recipient.clone();
                    return self.open_notes(dir, address);
                }
                C('a') | Key::Enter => {
                    directory.address = Some(Input::new(Target::Message, String::new()))
                }
                _ => (),
            }
            return Ok(());
        };
        self.open_notes(dir, recipient)
    }

    fn read_notes(&self, dir: &Path, recipient: &str) -> Result<Notes> {
        let notes: Notes = serde_json::from_value(call(
            dir,
            Request::RecipientNotes {
                context: self.context.clone(),
                recipient: recipient.to_owned(),
            },
        )?)?;
        ensure!(
            self.context == notes.context
                && recipient == notes.recipient
                && notes.proposal.is_some() == notes.proposal_version.is_some(),
            "Invalid recipient notes"
        );
        Ok(notes)
    }

    pub(super) fn open_notes(&mut self, dir: &Path, recipient: String) -> Result<()> {
        let notes = self.read_notes(dir, &recipient)?;
        let text = match &notes.proposal {
            Some(proposal) => proposal.clone(),
            None => draft::edit_text(dir, "recipient.md", notes.initial(), 8000)?,
        };
        self.review_notes(notes, text);
        Ok(())
    }

    fn review_notes(&mut self, notes: Notes, mut text: String) {
        if text.trim().is_empty() {
            text.clear();
        }
        if notes.proposal.is_none()
            && (text.trim_end() == notes.initial().trim_end()
                || (text.is_empty() && notes.version.is_none()))
        {
            self.notice = "Recipient notes unchanged".into();
            self.view = View::Browse;
            return;
        }
        self.scroll = 0;
        self.view = View::Notes(Box::new(Review {
            notes,
            current: None,
            request_id: Uuid::new_v4(),
            text,
            from_message: matches!(self.view, View::Browse),
            rejecting: false,
            reviewed: false,
        }));
    }

    pub(super) fn notes_key(&mut self, dir: &Path, key: Key) -> Result<()> {
        let View::Notes(review) = &mut self.view else {
            return Ok(());
        };
        if !review.rejecting && review.proposed() {
            if key == C('d') {
                review.request_id = Uuid::new_v4();
                review.rejecting = true;
                review.reviewed = false;
                self.scroll = 0;
                return Ok(());
            }
            if key == C('e') {
                let edited = draft::edit_text(dir, "recipient.md", &review.text, 8000)?;
                if edited.trim().is_empty() && review.notes.version.is_none() {
                    self.notice = "Use d to reject the suggestion".into();
                } else {
                    review.change(edited);
                    self.scroll = 0;
                }
                return Ok(());
            }
        }
        if key == C('y') {
            let mut retained = review.clone();
            let position = self.scroll;
            let Some(request) = self.confirm_notes()? else {
                return Ok(());
            };
            let receipt = match &request {
                Request::RejectRecipientNotes { .. } => {
                    "Suggestion rejected · saved notes unchanged"
                }
                Request::SaveRecipientNotes(edit) if edit.text.is_empty() => {
                    "Recipient notes cleared"
                }
                _ => "Recipient notes saved for future drafts",
            };
            if let Err(error) = call(dir, request) {
                if let Ok(saved) = self.read_notes(dir, &retained.notes.recipient)
                    && (saved.version != retained.notes.version
                        || saved.proposal_version != retained.notes.proposal_version)
                {
                    retained.current = Some(saved);
                }
                retained.reviewed = false;
                self.scroll = if retained.current.is_some() {
                    0
                } else {
                    position
                };
                self.view = View::Notes(retained);
                return Err(error);
            }
            self.notice = receipt.into();
        }
        Ok(())
    }

    fn confirm_notes(&mut self) -> Result<Option<Request>> {
        let View::Notes(review) = &self.view else {
            return Ok(None);
        };
        if !review.reviewed {
            self.notice = "PgDn to review all notes before confirming".into();
            return Ok(None);
        }
        let notes = &review.notes;
        ensure!(
            self.context == notes.context
                && (!review.from_message
                    || self
                        .rows
                        .get(self.selected)
                        .is_some_and(|m| m.contexts == [notes.context.as_str()]
                            && m.mail.to == notes.recipient)),
            "Recipient changed · review notes again"
        );
        let request_id = review.request_id;
        let context = notes.context.clone();
        let recipient = notes.recipient.clone();
        let request = if review.rejecting {
            Request::RejectRecipientNotes {
                request_id,
                context,
                recipient,
                proposal_version: notes
                    .proposal_version
                    .ok_or_else(|| anyhow::anyhow!("No suggestion to reject"))?,
            }
        } else {
            Request::SaveRecipientNotes(RecipientNotesEdit {
                request_id,
                context,
                recipient,
                version: notes.version,
                proposal_version: notes.proposal_version,
                text: review.text.clone(),
            })
        };
        self.view = View::Browse;
        self.scroll = self.saved_scroll;
        Ok(Some(request))
    }
}

#[cfg(test)]
mod tests {
    use super::super::tests::{render, sample};
    use super::*;

    fn notes(text: &str) -> Notes {
        Notes {
            context: "pilot".into(),
            recipient: "them@example.test".into(),
            version: (!text.is_empty()).then(Uuid::new_v4),
            text: text.into(),
            proposal: None,
            proposal_version: None,
        }
    }

    #[test]
    fn unchanged_template_empty_file_and_unchanged_notes_are_noops() {
        let mut app = sample();
        let blank = notes("");
        assert!(blank.initial().contains("Relationship") && blank.initial().contains("Tone"));
        for (saved, text) in [("", TEMPLATE), ("", " \n"), ("Use du", "Use du\n")] {
            app.review_notes(notes(saved), text.into());
            assert!(matches!(app.view, View::Browse));
            assert!(app.notice.contains("unchanged"));
        }
    }

    #[test]
    fn notes_work_before_sender_selection_and_do_not_approve_draft_actions() {
        let mut app = sample();
        app.rows[0].mail.from.clear();
        let dir = Path::new("/unused");
        let shifted = KeyEvent::new(C('P'), KeyModifiers::SHIFT);
        for state in ["ready", "sent"] {
            app.rows[0].reply.as_mut().unwrap().state = state.into();
            app.rows[0].mail.to.clear();
            assert!(
                app.key(dir, shifted)
                    .unwrap_err()
                    .to_string()
                    .contains("no recipient")
            );
            app.rows[0].mail.to = "them@example.test".into();
            app.review_notes(notes(""), "Colleague · friendly and brief".into());
            let screen = render(&mut app);
            for value in [
                "Recipient notes",
                "them@example.test",
                "Colleague",
                "y save notes",
            ] {
                assert!(screen.contains(value), "{value} in {screen}");
            }
            app.paste_contact("y");
            for key in [C('s'), C('d'), C('p'), C('P'), Key::Enter] {
                app.key(dir, key).unwrap();
                assert!(matches!(app.view, View::Notes(_)));
            }
            let Some(Request::SaveRecipientNotes(edit)) = app.confirm_notes().unwrap() else {
                panic!()
            };
            assert_eq!(edit.version, None);
            assert_eq!(edit.recipient, "them@example.test");
            assert_eq!(edit.context, "pilot");
            assert_eq!(edit.text, "Colleague · friendly and brief");
            assert!(matches!(app.view, View::Browse));
            assert_eq!(app.rows[0].reply.as_ref().unwrap().state, state);
        }
    }

    #[test]
    fn notes_retry_keeps_request_id_and_revision_until_text_changes() {
        let mut app = sample();
        let original = notes("Original");
        let version = original.version;
        app.review_notes(original, "Local change".into());
        let View::Notes(review) = &mut app.view else {
            panic!()
        };
        let id = review.request_id;
        review.current = Some(notes("Edited elsewhere"));
        let mut retry = review.clone();
        let screen = render(&mut app);
        for label in [
            "Current saved notes",
            "Edited elsewhere",
            "Your local edit",
            "Local change",
        ] {
            assert!(screen.contains(label), "{label} missing from {screen}");
        }
        let Some(Request::SaveRecipientNotes(edit)) = app.confirm_notes().unwrap() else {
            panic!()
        };
        assert_eq!(edit.request_id, id);
        assert_eq!(edit.version, version);
        assert_eq!(edit.text, "Local change");
        retry.change("Another edit".into());
        assert!(!retry.reviewed);
        assert_ne!(retry.request_id, id);
        assert_eq!(retry.notes.version, version);
    }

    #[test]
    fn clear_and_replacement_are_reviewed_separately_and_bound_to_recipient() {
        let mut app = sample();
        let dir = Path::new("/unused");
        app.review_notes(notes("Former colleague"), "Line\n".repeat(12));
        assert!(render(&mut app).contains("PgDn review notes"));
        app.key(dir, C('y')).unwrap();
        assert!(app.notice.contains("review all notes"));
        app.key(dir, Key::PageDown).unwrap();
        assert!(render(&mut app).contains("y save notes"));
        app.key(dir, Key::Esc).unwrap();
        assert!(app.confirm_notes().unwrap().is_none());
        let saved = notes("Former colleague");
        let version = saved.version;
        app.review_notes(saved, " \n".into());
        assert!(render(&mut app).contains("y clear notes"));
        let Some(Request::SaveRecipientNotes(edit)) = app.confirm_notes().unwrap() else {
            panic!()
        };
        assert_eq!(edit.version, version);
        assert!(edit.text.is_empty());
        app.review_notes(notes(""), "Private notes".into());
        render(&mut app);
        app.rows[0].mail.to = "other@example.test".into();
        assert!(app.confirm_notes().is_err());
    }

    fn pending() -> Notes {
        Notes {
            proposal: Some("Short and warm".into()),
            proposal_version: Some(Uuid::new_v4()),
            ..notes("Formal")
        }
    }

    #[test]
    fn suggestion_review_and_edited_replacement_pin_both_versions() {
        let mut app = sample();
        let notes = pending();
        let versions = (notes.version, notes.proposal_version);
        app.review_notes(notes, "Short and warm".into());
        assert!(app.confirm_notes().unwrap().is_none());
        let screen = render(&mut app);
        for value in [
            "Current notes",
            "Formal",
            "Model suggestion",
            "Short and warm",
            "d reject",
        ] {
            assert!(screen.contains(value), "{value} in {screen}");
        }
        let View::Notes(review) = &mut app.view else {
            panic!()
        };
        review.change("Short, warm and precise".into());
        assert!(app.confirm_notes().unwrap().is_none());
        assert!(render(&mut app).contains("Edited model suggestion"));
        let Some(Request::SaveRecipientNotes(edit)) = app.confirm_notes().unwrap() else {
            panic!()
        };
        assert_eq!((edit.version, edit.proposal_version), versions);
        assert_eq!(edit.text, "Short, warm and precise");
    }

    #[test]
    fn rejecting_requires_its_own_confirmation_and_escape_keeps_the_suggestion() {
        let mut app = sample();
        let dir = Path::new("/unused");
        app.review_notes(pending(), "Short and warm".into());
        app.key(dir, Key::Esc).unwrap();
        assert!(app.confirm_notes().unwrap().is_none());
        let notes = pending();
        let expected = notes.proposal_version.unwrap();
        app.review_notes(notes, "Short and warm".into());
        render(&mut app);
        app.key(dir, C('d')).unwrap();
        assert!(app.confirm_notes().unwrap().is_none());
        assert!(render(&mut app).contains("y reject suggestion"));
        let Some(Request::RejectRecipientNotes {
            proposal_version,
            recipient,
            ..
        }) = app.confirm_notes().unwrap()
        else {
            panic!()
        };
        assert_eq!(proposal_version, expected);
        assert_eq!(recipient, "them@example.test");
        assert_eq!(app.rows[0].reply.as_ref().unwrap().state, "ready");
    }

    #[test]
    fn empty_outbox_supports_directory_input_and_suggestion_review() {
        let mut app = sample();
        let dir = Path::new("/unused");
        app.rows.clear();
        assert!(render(&mut app).contains("R Recipient files"));
        app.view = View::Directory(Box::default());
        app.key(dir, C('a')).unwrap();
        app.paste("y@example.test");
        assert!(app.editing() && render(&mut app).contains("y@example.test"));
        app.key(dir, Key::Esc).unwrap();
        let View::Directory(directory) = &mut app.view else {
            panic!()
        };
        directory.entries = vec![
            Entry {
                recipient: "them@example.test".into(),
                pending: true,
            },
            Entry {
                recipient: "other@example.test".into(),
                pending: false,
            },
        ];
        assert!(render(&mut app).contains("Model suggestion"));
        app.key(dir, C('j')).unwrap();
        assert!(matches!(&app.view, View::Directory(d) if d.selected == 1));
        app.key(dir, C('k')).unwrap();
        app.review_notes(pending(), "Short and warm".into());
        render(&mut app);
        let Some(Request::SaveRecipientNotes(edit)) = app.confirm_notes().unwrap() else {
            panic!()
        };
        assert!(edit.proposal_version.is_some());
        assert_eq!(edit.text, "Short and warm");
    }
}
