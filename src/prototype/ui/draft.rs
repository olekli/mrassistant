//! Task replies stay in the reader, including while the mailbox uses NeoMutt.
//! An open Input freezes refresh. Every action additionally pins the reply's UUID
//! and revision so another reader's edit can never inherit a send confirmation.
use super::*;
use anyhow::Context;
use std::cell::Cell;
use std::fs;
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};

impl Reply {
    pub(super) fn can_choose_from(&self) -> bool {
        self.state == "ready" && !self.senders.is_empty()
    }

    pub(super) fn status(&self) -> (&'static str, &'static str) {
        match self.state.as_str() {
            "pending" => ("…", "Drafting"),
            "failed" => ("!", "Failed"),
            "ready" => ("D", "Draft"),
            "queued" => ("…", "Queued"),
            "sending" => ("…", "Sending"),
            "sent" => ("→", "Sent"),
            _ => ("!", "Unknown"),
        }
    }

    pub(super) fn actions(&self, from: &str, to: &str) -> &'static [&'static str] {
        match self.state.as_str() {
            "pending" => &["discard-draft"],
            "failed" => &["retry-draft", "discard-draft"],
            "ready" if from.is_empty() || to.is_empty() => {
                &["edit-draft", "draft-cc", "discard-draft"]
            }
            "ready" => &["edit-draft", "send-draft", "draft-cc", "discard-draft"],
            _ => &[],
        }
    }

    pub(super) fn envelope(&self, message: &Message) -> Vec<Line<'static>> {
        let mail = &message.mail;
        let status = match self.state.as_str() {
            "ready" if mail.from.is_empty() && self.can_choose_from() => "Draft · choose a sender",
            "ready" if mail.from.is_empty() || mail.to.is_empty() => "Draft · sending unavailable",
            "ready" => "Draft · not sent",
            "pending" => "Preparing reply…",
            "failed" => "Draft failed · not sent",
            "queued" => "Queued for sending",
            "sending" => "Sending…",
            "sent" if self.source.is_empty() => "Sent message",
            "sent" => "Sent reply",
            _ => "Delivery uncertain · verify before replying again",
        };
        let mut lines = vec![Line::from(status.bold())];
        if let Some(problem) = &self.problem {
            lines.push(clean(problem).fg(theme::ERROR).into());
        }
        lines.extend(self.addresses(message));
        lines
    }

    pub(super) fn addresses(&self, message: &Message) -> Vec<Line<'static>> {
        let mail = &message.mail;
        let mut lines = Vec::new();
        if !mail.from.is_empty() {
            lines.push(header("From", &mail.from));
        }
        if !mail.to.is_empty() {
            lines.push(header("To", &mail.to));
        }
        if !mail.cc.is_empty() {
            lines.push(header("Cc", &mail.cc));
        }
        if let Some(address) = &self.bcc {
            lines.push(header("Auto Bcc", address));
        }
        lines
    }

    pub(super) fn edit(
        &self,
        m: &Message,
        request_id: Uuid,
        action: &str,
        body: Option<String>,
    ) -> DraftEdit {
        let send = action == "send";
        DraftEdit {
            id: self.id,
            request_id,
            revision: m.revision,
            action: action.to_owned(),
            body,
            cc: if send { m.send_cc() } else { None },
            bcc: if send { self.bcc.clone() } else { None },
        }
    }

    pub(super) fn lines(&self, message: &Message, text: &str) -> Vec<Line<'static>> {
        let mail = &message.mail;
        let mut lines = self.envelope(message);
        lines.push(header("Subject", &mail.subject));
        if self.state == "sent" {
            lines.push(header("Date", &mail.date));
        }
        lines.push(Line::default());
        lines.extend(body::lines(text));
        lines
    }
}

impl DraftEdit {
    // This is a read after an unsuccessful save. The result is display-only:
    // never transfer the local approval or revision to a newer draft.
    pub(super) fn changed_version(&self, dir: &Path, context: &str) -> Option<Box<Message>> {
        let rows: Vec<Message> = serde_json::from_value(
            call(
                dir,
                Request::Outbox {
                    context: context.to_owned(),
                },
            )
            .ok()?,
        )
        .ok()?;
        rows.into_iter()
            .find(|m| {
                !m.ignored
                    && m.contexts == [context]
                    && m.revision != self.revision
                    && m.reply.as_ref().is_some_and(|reply| reply.id == self.id)
            })
            .map(Box::new)
    }

    pub(super) fn review_lines(
        &self,
        m: &Message,
        reply: &Reply,
        current: Option<&Message>,
    ) -> Vec<Line<'static>> {
        let mut lines = reply.lines(m, self.body.as_deref().unwrap_or(&reply.body));
        if self.action == "cc"
            && let Some(cc) = &self.cc
        {
            lines.insert(0, header("Proposed Cc", &cc.join(", ")));
        }
        if let Some(saved) = current
            && let Some(version) = &saved.reply
            && version.id == self.id
        {
            lines.insert(0, Line::from("Your local edit".fg(theme::WHEN).bold()));
            lines.push(Line::default());
            lines.push(Line::from("Current saved version".fg(theme::LABEL).bold()));
            lines.extend(version.lines(saved, &version.body));
        }
        lines
    }

    pub(super) fn matches_draft(&self, m: &Message, reply: &Reply) -> bool {
        self.id == reply.id
            && self.revision == m.revision
            && (self.action != "send" || (self.cc == m.send_cc() && self.bcc == reply.bcc))
    }

    pub(super) fn copy_summary(&self) -> Option<String> {
        match (&self.cc, &self.bcc) {
            (Some(cc), Some(_)) => Some(format!("Cc  {}   Auto Bcc  1", cc.len())),
            (Some(cc), None) => Some(format!("Cc  {}", cc.len())),
            (None, Some(_)) => Some("Auto Bcc  1".into()),
            _ => None,
        }
    }
}

// Confirmation stays pinned to one revision. Keep a contiguous record of
// the wrapped recipient lines seen, so resizing cannot skip a hidden copy.
#[derive(Default)]
pub(super) struct RecipientReview {
    covered: Cell<(u16, usize)>,
    ready: Cell<bool>,
}

impl RecipientReview {
    pub(super) fn missing(&self, edit: &DraftEdit) -> Option<&'static str> {
        if edit.action != "send" || self.ready.get() {
            return None;
        }
        if edit.bcc.is_some() {
            Some("Scroll to review all recipients including Bcc before sending")
        } else if edit.cc.is_some() {
            Some("Scroll to review all Cc recipients before sending")
        } else {
            Some("Scroll to review the recipient before sending")
        }
    }

    pub(super) fn send_keys(
        &self,
        edit: &DraftEdit,
        m: &Message,
        reply: &Reply,
        area: Rect,
        scroll: u16,
    ) -> &'static str {
        const SEND: &str = "y send now   Esc cancel   j/k scroll";
        if !edit.matches_draft(m, reply) {
            return "Draft changed · Esc cancel";
        }
        if area.width < 28 || area.height < 5 {
            self.ready.set(false);
            self.covered.set((0, 0));
            return "Enlarge to review recipients";
        }
        if self.ready.get() {
            return SEND;
        }
        let (width, seen) = self.covered.get();
        let seen = if width == area.width { seen } else { 0 };
        if usize::from(scroll) > seen {
            return "PgUp review recipients   Esc cancel";
        }
        let through = seen.max(usize::from(scroll) + usize::from(area.height));
        self.covered.set((area.width, through));
        let height = Paragraph::new(reply.envelope(m))
            .wrap(Wrap { trim: false })
            .line_count(area.width);
        if through >= height {
            self.ready.set(true);
            SEND
        } else if edit.bcc.is_some() {
            "PgDn review Bcc   Esc cancel   j/k scroll"
        } else if edit.cc.is_some() {
            "PgDn review Cc   Esc cancel   j/k scroll"
        } else {
            "PgDn review To   Esc cancel   j/k scroll"
        }
    }
}

impl Message {
    // Bind approval to the exact canonical list shown in this revision.
    pub(super) fn send_cc(&self) -> Option<Vec<String>> {
        (!self.mail.cc.is_empty()).then(|| self.mail.cc.split(", ").map(str::to_owned).collect())
    }
}

impl App {
    pub(super) fn focused_reply(&self) -> Option<&Reply> {
        if self.mode == Mode::Task && self.focus_mail {
            self.message()?.reply.as_ref()
        } else {
            None
        }
    }

    pub(super) fn draft_shortcuts(&self) -> Vec<&'static str> {
        self.completions()
            .into_iter()
            .filter_map(|command| match command {
                "edit-draft" if self.vim => Some("i edit"),
                "edit-draft" => Some("e edit"),
                "send-draft" => Some(":send-draft"),
                "discard-draft" => Some(":discard-draft"),
                "draft-from" => Some(":draft-from"),
                "draft-cc" => Some(":draft-cc"),
                "retry-draft" => Some(":retry-draft"),
                _ => None,
            })
            .chain(
                (self.workspace
                    && self
                        .focused_reply()
                        .is_some_and(|r| matches!(r.state.as_str(), "ready" | "sent")))
                .then_some("Ctrl-w O p preferences"),
            )
            .chain(["Esc back", "PgUp/Dn scroll"])
            .collect()
    }

    pub(super) fn pending_draft(&self) -> Option<&DraftEdit> {
        self.input.as_ref()?.draft.as_ref()
    }

    pub(super) fn begin_draft(
        &mut self,
        dir: &Path,
        request_id: Uuid,
        action: &str,
        body: Option<String>,
    ) -> Result<()> {
        if action == "cc" && body.is_none() {
            self.redraw = true;
        }
        let reply = self.focused_reply().context("Select a draft first")?;
        let message = self.message().unwrap();
        let mut edit = reply.edit(message, request_id, action, body);
        if action == "cc" {
            let Some(cc) = edit_cc(dir, &message.mail.cc, edit.body.take().as_deref())? else {
                self.input = None;
                self.notice = "Cc unchanged".into();
                return Ok(());
            };
            edit.cc = Some(cc);
        }
        self.input.as_mut().unwrap().draft = Some(edit);
        self.scroll = 0;
        self.motion.clear_detail();
        if matches!(action, "retry" | "from" | "cc") {
            self.apply_draft(dir)?;
        }
        Ok(())
    }

    fn apply_draft(&mut self, dir: &Path) -> Result<()> {
        let edit = self.pending_draft().unwrap().clone();
        let reply = self.focused_reply().context("Select a draft first")?;
        ensure!(
            edit.matches_draft(self.message().unwrap(), reply),
            "Draft changed · cancel and review again"
        );
        if let Some(message) = self.input.as_ref().unwrap().recipients.missing(&edit) {
            anyhow::bail!(message);
        }
        let source = reply.source.clone();
        let action = edit.action.clone();
        let cleared = edit.cc.as_ref().is_some_and(Vec::is_empty);
        self.input.as_mut().unwrap().submitted = true;
        let result = match call(dir, Request::Draft(edit.clone())) {
            Ok(result) => result,
            Err(error) => {
                if matches!(action.as_str(), "edit" | "cc") {
                    if let Some(current) = edit.changed_version(dir, self.context()) {
                        self.input.as_mut().unwrap().saved_draft = Some(current);
                        self.scroll = 0;
                    }
                } else {
                    // Enter or a second y must never repeat an approval
                    // whose receipt may have been lost in transit.
                    self.input = None;
                    self.scroll = 0;
                    self.refresh(dir);
                }
                return Err(error);
            }
        };
        self.input = None;
        self.scroll = 0;
        self.notice = match action.as_str() {
            "edit" => "Draft saved",
            "from" => "Sender saved",
            "cc" if cleared => "Cc cleared",
            "cc" => "Cc saved",
            "discard" => {
                self.remember_linked(source);
                self.detail = false;
                "Draft discarded"
            }
            "retry" => "Draft requested",
            _ if result["state"] == "sent" => "Reply sent",
            _ => "Send requested · check delivery status",
        }
        .into();
        self.refresh(dir);
        Ok(())
    }

    pub(super) fn draft_key(&mut self, dir: &Path, key: KeyEvent) -> Result<()> {
        if !key.modifiers.is_empty() {
            return Ok(());
        }
        let action = self.pending_draft().unwrap().action.as_str();
        // Never approve by repeating Enter or pasting into the command line.
        match (key.code, action) {
            (Key::Esc | Key::Char('n'), _) => {
                self.input = None;
                self.scroll = 0;
            }
            (Key::Char('j') | Key::Down, _) => self.scroll_by(1),
            (Key::Char('k') | Key::Up, _) => self.scroll_by(-1),
            (Key::PageDown, _) => self.scroll_by(5),
            (Key::PageUp, _) => self.scroll_by(-5),
            (Key::Char('y'), "send" | "discard")
            | (Key::Enter, "retry" | "edit" | "from" | "cc") => self.apply_draft(dir)?,
            _ => (),
        }
        Ok(())
    }

    pub(super) fn review_draft(
        &self,
        frame: &mut Frame,
        main: Rect,
        info: Rect,
        footer: Rect,
        edit: &DraftEdit,
    ) {
        let Some(m) = self.message() else { return };
        let Some(reply) = &m.reply else { return };
        let lines = if matches!(edit.action.as_str(), "edit" | "cc") {
            let saved = self.input.as_ref().and_then(|i| i.saved_draft.as_deref());
            edit.review_lines(m, reply, saved)
        } else {
            reply.lines(m, &reply.body)
        };
        self.focused_text(frame, main, lines);
        let destination = match (edit.action.as_str(), &edit.cc) {
            ("cc", Some(cc)) => format!("Proposed Cc  {}", clean(&cc.join(", "))),
            ("send", _) => edit.copy_summary().map_or_else(
                || format!("To  {}", clean(&m.mail.to)),
                |summary| format!("{summary}   To  {}", clean(&m.mail.to)),
            ),
            _ => format!("To  {}", clean(&m.mail.to)),
        };
        let hint = if self.notice_error {
            clean(&self.notice).fg(theme::ERROR)
        } else {
            destination.fg(theme::LABEL)
        };
        frame.render_widget(Paragraph::new(hint), info);
        let keys = match edit.action.as_str() {
            "send" => {
                self.input
                    .as_ref()
                    .unwrap()
                    .recipients
                    .send_keys(edit, m, reply, main, self.scroll)
            }
            "discard" => "y discard draft   Esc cancel   j/k scroll",
            "edit" | "cc" => "Enter retry save   Esc abandon edits   j/k scroll",
            _ => "Enter retry request   Esc cancel",
        };
        frame.render_widget(
            Paragraph::new(theme::hints(keys)).style(theme::strip().fg(theme::WHEN)),
            footer,
        );
    }

    pub(super) fn edit_draft(&mut self, dir: &Path) -> Result<()> {
        let reply = self.focused_reply().context("Select a draft first")?;
        let result = edit_body(dir, &reply.body);
        match result {
            Ok(body) if body != reply.body => {
                self.input.as_mut().unwrap().draft.as_mut().unwrap().body = Some(body);
                self.apply_draft(dir)
            }
            other => {
                self.input = None;
                other?;
                self.notice = "Draft unchanged".into();
                Ok(())
            }
        }
    }
}

// Support both a literal executable path containing spaces and a command with
// quoted options. Never pass the command or the edited file through a shell.
fn editor_command(editor: &str) -> Result<Command> {
    let argv = if Path::new(editor).is_file() {
        vec![editor.to_owned()]
    } else {
        shlex::split(editor).context("Check quoting in $EDITOR")?
    };
    let (program, args) = argv
        .split_first()
        .filter(|(program, _)| !program.is_empty())
        .context("Set $EDITOR to an editor command")?;
    let mut child = Command::new(program);
    if matches!(
        Path::new(child.get_program())
            .file_name()
            .and_then(|s| s.to_str()),
        Some("vi" | "vim" | "nvim")
    ) {
        child.args([
            "-n",
            "-i",
            "NONE",
            "--cmd",
            "set nomodeline nobackup nowritebackup noundofile",
        ]);
    }
    child.args(args);
    Ok(child)
}

pub(super) fn edit_text(dir: &Path, name: &str, text: &str, limit: u64) -> Result<String> {
    let editor = ["EDITOR", "VISUAL"]
        .into_iter()
        .filter_map(|k| std::env::var(k).ok())
        .find(|cmd| !cmd.trim().is_empty())
        .unwrap_or_else(|| "vi".to_owned());
    let mut child = editor_command(&editor)?;
    let temp = tempfile::Builder::new()
        .prefix("mra-edit-")
        .permissions(fs::Permissions::from_mode(0o700))
        .tempdir_in(dir.canonicalize()?)?;
    let path = temp.path().join(name);
    let mut file = fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(&path)?;
    write!(file, "{text}")?;
    drop(file);
    child.arg(&path);
    let status = run_terminal(&mut child);
    ensure!(
        status
            .context("Could not start editor · check $EDITOR")?
            .success(),
        "Editor cancelled · unchanged"
    );
    // Editors can save via rename, so check the path again after they exit.
    let meta = path.symlink_metadata()?;
    ensure!(
        meta.is_file() && meta.len() <= limit,
        "Invalid or oversized edit · unchanged"
    );
    Ok(fs::read_to_string(path)?.replace("\r\n", "\n"))
}

pub(super) fn edit_cc(
    dir: &Path,
    current: &str,
    inline: Option<&str>,
) -> Result<Option<Vec<String>>> {
    let edited;
    let text = if let Some(value) = inline {
        value
    } else {
        edited = edit_text(dir, "cc.txt", &format!("{current}\n"), 32768)?;
        edited.strip_suffix('\n').unwrap_or(&edited)
    };
    ensure!(
        !text.chars().any(char::is_control),
        "Use one comma-separated line of Cc addresses"
    );
    let mut cc = Vec::new();
    if !text.trim().is_empty() {
        for entry in text.split(',').map(str::trim) {
            ensure!(
                !entry.contains(['<', '>']),
                "Use only email addresses in Cc"
            );
            cc.push(mail::mailbox(entry).context("Use comma-separated email addresses in Cc")?);
        }
    }
    ensure!(cc.len() <= 20, "Provide at most 20 Cc addresses");
    Ok((cc.join(", ") != current).then_some(cc))
}

pub(super) fn edit_body(dir: &Path, text: &str) -> Result<String> {
    let body = edit_text(dir, "reply.txt", &format!("{text}\n"), 65538)?;
    let body = body.strip_suffix('\n').unwrap_or(&body);
    ensure!(
        !body.trim().is_empty(),
        "Empty edit · use :discard-draft to discard"
    );
    ensure!(
        body.len() <= 32768
            && !body
                .chars()
                .any(|c| c.is_control() && !matches!(c, '\n' | '\t')),
        "Use plain text up to 32768 bytes · draft unchanged"
    );
    Ok(body.to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn editor_arguments_are_quoted_without_shell_expansion() {
        let command = editor_command(r#"'/a path/editor' --wait "one two" '$HOME'"#).unwrap();
        assert_eq!(command.get_program(), "/a path/editor");
        assert!(command.get_args().eq(["--wait", "one two", "$HOME"]));
        for invalid in ["", "'' --wait", "editor 'unclosed"] {
            assert!(editor_command(invalid).is_err());
        }
    }

    #[test]
    fn cc_editor_preserves_the_local_part_and_never_drops_empty_or_invalid_entries() {
        let edit = |s| edit_cc(Path::new("/unused"), "a@example.test", Some(s));
        assert_eq!(edit("a@example.test").unwrap(), None);
        assert_eq!(edit("").unwrap(), Some(vec![]));
        assert_eq!(
            edit("A+test@Example.TEST, b@example.test")
                .unwrap()
                .unwrap(),
            ["A+test@example.test", "b@example.test"]
        );
        for value in [
            "a@example.test,",
            "a@example.test,,b@example.test",
            "A <a@example.test>",
            "a@example.test\nBcc: extra@example.test",
        ] {
            assert!(edit(value).is_err());
        }
    }
}
