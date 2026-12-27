//! Optional native index and pager for the isolated pilot. The only thing a
//! macro can hand back is a shortcut, its layout and a displayed row's identity.
//! All editing, confirmation and durable review go through the regular reader.
use super::*;
use anyhow::Context;
use crossterm::terminal;
use std::fs;
use std::os::unix::fs::PermissionsExt;

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Reader {
    Builtin,
    NeoMutt,
    Comparison,
}

// Older NeoMutt defaults to explicitly setting ANSI white on black.
const MONO: &str = r#"
color normal default default
color indicator reverse default default
color status reverse default default
"#;

// Use ncurses' xterm palette. Even with COLORTERM=truecolor the pager can
// reject RGB values (older releases and terminals without direct terminfo).
// Index 16 is black independently of the user's first 16 ANSI colours.
const GRAPHITE: &str = r#"
set header_color_partial=yes
color normal color252 color16
color indicator color255 color239
color status color254 color236
color status bold color183 color236 '^  (Triage|Mail)'
color status color240 color236 '─+'
color status bold color117 color236 '  (A|R|x|W|U|:|[?]|:q|j/k|l|h|/|t) ' 1
color index_author bold color252 color16 '~A'
color index_date color248 color16
color index_number color248 color16
color index_label color248 color16
color index_flags bold color117 color16 '~N'
color tree color183 color16
color hdrdefault color252 color234
color body color117 color16 '[[][1-9][0-9]{0,2}[]]'
color header bold color183 color234 '^ *[[:alpha:]-]+:'
color header color240 color234 '^  ─+'
color signature color248 color16
color quoted color248 color16
color quoted1 color183 color16
color quoted2 color248 color16
color search bold color255 color239
color error color210 color16
"#;

// NeoMutt's smart case uses case-insensitive matching for lowercase regexes.
const REFERENCES: &str =
    r"[[:alnum:]._%+-]+@[[:alnum:].-]+[.][[:alpha:]]{2,}|[[:alpha:]]{2,12}-[0-9]+";
const LINKS: &str =
    r#"(https?://|ftp://|file:|news:|www[.])[^[:space:]<>"]*[^][[:space:]<>".,;:!?)}]"#;
const NUMERIC_DATE: &str = r"[0-9]{1,2}[.][0-9]{1,2}[.]([0-9]{2,4})?";
const DATES: &str = concat!(
    r"([01]?[0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9])?([ ]*(uhr|am|pm))?|",
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}|",
    r"[0-9]{1,2}(st|nd|rd|th|[.])? (jan(uary|uar)?|feb(ruary|ruar)?|mar(ch)?|märz|",
    r"apr(il)?|may|mai|jun(e|i)?|jul(y|i)?|aug(ust)?|sep(tember)?|o[ck]t(ober)?|nov(ember)?|de[cz](ember)?)|",
    r"today|tomorrow|yesterday|heute|morgen|gestern|monday|tuesday|wednesday|thursday|friday|saturday|sunday|",
    r"montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonntag|deadline|due date|abgabefrist|frist|fällig|spätestens",
);
const REQUESTS: &str = concat!(
    r"(please )?(confirm|approve|review|reply|respond)|",
    r"bitte (bestätigen|prüfen|antworten|freigeben)|rückmeldung|bescheid",
);

// NeoMutt matches from the previous match's end. Consuming spaces at both
// ends would skip the second word of e.g. "Friday please confirm". Its
// regex syntax is that of the local libc. These go in double-quoted tokens.
const WORD_BOUNDARIES: (&str, &str) = if cfg!(target_vendor = "apple") {
    ("[[:<:]]", "[[:>:]]")
} else if cfg!(target_env = "gnu") {
    (r"\134<", r"\134>")
} else {
    ("(^|[^[:alnum:]_])", "([^[:alnum:]_]|$)")
};

fn literal_keyword(term: &str) -> String {
    use std::fmt::Write;
    // Two parsers run here. First quote metacharacters for POSIX ERE.
    // Encode the result as NeoMutt octal escapes in a double-quoted rc
    // token. No input byte can terminate the token or request expansion.
    let mut encoded = String::new();
    for byte in term.to_lowercase().bytes() {
        if br"\.^$*+?()|[{".contains(&byte) {
            encoded.push_str(r"\134");
        }
        write!(encoded, r"\{byte:03o}").unwrap();
    }
    encoded
}

fn colors(rc: &mut String, term: &str, keywords: &[String]) {
    use std::fmt::Write;
    if !(term.contains("256color") || term.ends_with("-direct") || term == "xterm-kitty") {
        // Unsupported palette indexes cause startup warnings on 8-colour terminals.
        rc.push_str(
            "color normal white black\ncolor indicator black white\ncolor status black white\n",
        );
        return;
    }
    let (left, right) = WORD_BOUNDARIES;
    rc.push_str(GRAPHITE);
    for (target, paper) in [("header", 234), ("body", 16)] {
        writeln!(
            rc,
            r#"color {target} color117 color{paper} "{left}{REFERENCES}""#
        )
        .unwrap();
        writeln!(
            rc,
            "color {target} underline color117 color{paper} '{LINKS}'"
        )
        .unwrap();
        writeln!(
            rc,
            "color {target} bold color222 color{paper} '{NUMERIC_DATE}'"
        )
        .unwrap();
        for (color, pattern) in [
            (222, DATES),
            (115, REQUESTS),
            (210, "overdue|past due|überfällig"),
        ] {
            writeln!(
                rc,
                r#"color {target} bold color{color} color{paper} "{left}({pattern}){right}""#
            )
            .unwrap();
        }
        for word in keywords {
            let alnum = |c: char| c.is_alphanumeric() || c == '_';
            let left = if word.starts_with(alnum) { left } else { "" };
            let right = if word.ends_with(alnum) { right } else { "" };
            writeln!(
                rc,
                r#"color {target} bold underline color117 color{paper} "{left}{}{right}""#,
                literal_keyword(word),
            )
            .unwrap();
        }
    }
}

// Use fixed filenames relative to the private HOME. Never interpolate a
// subject, address, Message-ID, message note or path into a shell command.
const KEYS: &[(&str, Key)] = &[
    (":", Key::Char(':')),
    ("x", Key::Char('x')),
    ("a", Key::Char('a')),
    ("t", Key::Char('t')),
    ("e", Key::Char('e')),
    ("r", Key::Char('r')),
    ("i", Key::Char('i')),
    ("/", Key::Char('/')),
    ("u", Key::Char('u')),
    ("m", Key::Char('m')),
    ("<F4>", Key::F(4)),
    ("<F5>", Key::F(5)),
    ("<F6>", Key::F(6)),
    ("<F7>", Key::F(7)),
];

// NeoMutt has one pager keymap shared by the preview and full message.
// Switching these local rc files keeps the selected message and scroll
// position in the running pager. Clear the conflicting Meta bindings first.
const VIM_COMMON: &str = r#"
# Recent NeoMutt removes noop bindings. Clear every default Alt chord
# before assigning bare Escape, even when older releases only warn once.
bind index <Esc><Tab> noop
bind index <Esc>V noop
bind index <Esc>i noop
bind index <Esc>l noop
bind index <Esc>t noop
bind index <Esc>v noop
bind pager <Esc>/ noop
bind index,pager <Esc>C noop
bind index,pager <Esc>P noop
bind index,pager <Esc>c noop
bind index,pager <Esc>d noop
bind index,pager <Esc>e noop
bind index,pager <Esc>k noop
bind index,pager <Esc>n noop
bind index,pager <Esc>p noop
bind index,pager <Esc>r noop
bind index,pager <Esc>s noop
bind index,pager <Esc>u noop
bind editor <Esc>? noop
bind editor <Esc>b noop
bind editor <Esc>c noop
bind editor <Esc>d noop
bind editor <Esc>f noop
bind editor <Esc>l noop
bind editor <Esc>u noop
# An empty query cancels a search or message jump. A global abort_key
# would also consume Esc in the pager before its Back binding runs.
macro editor <Esc> '<kill-line><enter>'
bind index,pager <space> noop
# A bare next-undeleted drops to the full index at the last message.
macro pager J '<exit><next-undeleted><display-message>'
macro pager K '<exit><previous-undeleted><display-message>'
macro pager <Down> j
macro pager <Up> k
bind index,pager \Cd half-down
bind index,pager \Cu half-up
bind index gg first-entry
bind index G last-entry
bind index l display-message
"#;

const VIM_PREVIEW: &str = r#"
macro pager j J
macro pager k K
macro pager gg '<exit><first-entry><display-message>'
macro pager G '<exit><last-entry><display-message>'
macro pager l '<enter-command>source detail.rc<enter>'
macro pager <return> '<enter-command>source detail.rc<enter>'
macro pager <enter> '<enter-command>source detail.rc<enter>'
"#;

const VIM_DETAIL: &str = r#"
set pager_index_lines=0
bind pager j next-line
bind pager k previous-line
bind pager gg top
bind pager G bottom
bind pager l noop
macro pager h '<enter-command>source preview.rc<enter>'
macro pager q '<enter-command>source preview.rc<enter>'
macro pager <Esc> '<enter-command>source preview.rc<enter>'
macro pager <return> '<enter-command>source preview.rc<enter>'
macro pager <enter> '<enter-command>source preview.rc<enter>'
"#;

struct Handoff {
    key: KeyEvent,
    detail: bool,
    leader: bool,
}

enum Keymap {
    Classic,
    VimPreview,
    VimDetail,
}

fn bind_handoffs(
    rc: &mut String,
    picks: &mut Vec<Handoff>,
    map: Keymap,
    live: bool,
    triage: bool,
    prefs: &Preferences,
) {
    use std::fmt::Write;
    let detail = matches!(map, Keymap::VimDetail);
    let mut register = |name: &str, key, leader| {
        let i = picks.len();
        // Quit from the index. In NeoMutt 20260616 a pager-level quit
        // can close the mailbox but leave the empty index running.
        let handoff = format!("<pipe-message>cat > ~/pick-{i}<enter><quit>");
        if !detail {
            writeln!(rc, "macro index {name} '{handoff}'").unwrap();
        }
        writeln!(rc, "macro pager {name} '<exit>{handoff}'").unwrap();
        picks.push(Handoff {
            key,
            detail,
            leader,
        });
    };
    for (binding, _) in prefs.bindings() {
        match binding.code {
            Key::Char(ch) if binding.modifiers.is_empty() => {
                register(&ch.to_string(), binding, false)
            }
            Key::Char('t') if binding.modifiers == KeyModifiers::CONTROL => {
                register(r"\Ct", binding, false)
            }
            Key::F(n) => register(&format!("<F{n}>"), binding, false),
            _ => (),
        }
    }
    let mut bind = |name: &str, key: Key, leader| register(name, key.into(), leader);
    for &(name, key) in KEYS {
        bind(name, key, false);
    }
    if live {
        for name in ["H", "B", "U"] {
            bind(name, Key::Char(name.chars().next().unwrap()), false);
        }
    }
    if triage {
        for ch in ['A', 'X', 'W'] {
            bind(&ch.to_string(), Key::Char(ch), false);
        }
    }
    if !matches!(map, Keymap::Classic) {
        if triage {
            bind("R", Key::Char('R'), false);
        }
        if !detail {
            bind("h", Key::Esc, false);
            bind("<Esc>", Key::Esc, false);
            for ch in ['q', 'n', 'N'] {
                bind(&ch.to_string(), Key::Char(ch), false);
            }
        }
        for ch in ['?', 'p'] {
            bind(&ch.to_string(), Key::Char(ch), false);
        }
    }
    for (ch, _) in vim::leaders() {
        bind(&format!("<space>{ch}"), Key::Char(ch), true);
    }
}

fn pager_shortcuts(triage: bool, detail: bool, width: u16, live: bool) -> String {
    // Leave room for the position and the NeoMutt label. Keep complete
    // hints in narrow splits and expose all commands through ?.
    let primary = match (detail, triage, width) {
        (_, true, 36..50) => return "W Apply all  ? More".into(),
        (_, _, 0..50) => return "? More".into(),
        (true, true, 50..68) => "h Back  ",
        (true, _, 60..) => "h Back  j/k scroll  ",
        (true, _, _) => "h Back  ",
        (false, true, 80..) => "A Acknowledge  R Reply  x Ignore  ",
        (false, false, 62..) => "/ Search  l View  ",
        _ => "",
    };
    let review = if triage { "W Apply all  " } else { "" };
    let links = if live && width >= 96 { "  U Links" } else { "" };
    format!("{primary}{review}: Action{links}  ? More")
}

// Build a temporary text/plain projection. No active MIME content,
// attachment handlers, untrusted X-Pilot-ID fields or raw headers from
// the production mailbox are copied to the client.
fn live_message(row: &Message, context: &str, body: &str) -> Vec<u8> {
    use base64::{Engine, engine::general_purpose::STANDARD};
    let m = &row.mail;
    let mut bytes=format!("From: {}\nTo: {}\nCc: {}\nDate: {}\nSubject: {}\nMessage-ID: <{}@pilot.invalid>\nReferences: <{}@pilot.invalid>\n",
        clean(&m.from),clean(&m.to),clean(&m.cc),clean(&m.date),clean(&m.subject),
        m.fingerprint,row.thread).into_bytes();
    if let Some(summary) = row.thread_summary(context) {
        bytes.extend(format!("X-Thread: {}\n", clean(summary)).as_bytes());
    }
    bytes.extend(b"MIME-Version: 1.0\nContent-Type: text/plain; charset=UTF-8\nContent-Transfer-Encoding: base64\n\n");
    for line in STANDARD.encode(body).as_bytes().chunks(76) {
        bytes.extend(line);
        bytes.push(b'\n');
    }
    bytes
}

// Narrow native indexes omit X-Label. Prefix only the projected Subject,
// preserving folded headers, original encodings and the entire MIME body.
fn append_flagged(bytes: &mut Vec<u8>, raw: &[u8], badge: &str) {
    let mut rest = raw;
    for line in raw.split_inclusive(|&byte| byte == b'\n') {
        if line == b"\n" || line == b"\r\n" {
            break;
        }
        if line
            .get(..8)
            .is_some_and(|s| s.eq_ignore_ascii_case(b"Subject:"))
        {
            bytes.extend_from_slice(format!("Subject: {badge} ").as_bytes());
            let value = &rest[8..];
            bytes.extend_from_slice(value.strip_prefix(b" ").unwrap_or(value));
            return;
        }
        bytes.extend_from_slice(line);
        rest = &rest[line.len()..];
    }
    bytes.extend_from_slice(format!("Subject: {badge} (no subject)\n").as_bytes());
    bytes.extend_from_slice(rest);
}

fn project(
    row: &Message,
    task: Option<&Todo>,
    triage: bool,
    choice: Option<(&str, bool)>,
    token: &str,
    raw: &[u8],
) -> Vec<u8> {
    let contexts = clean(&row.contexts.join(", "));
    let summary = clean(&row.mail.summary);
    let mut label = contexts.clone();
    let mut headers = format!("X-Pilot-ID: {token}\nX-Context: {contexts}\n");
    if let Some(note) = row.exclusion_note() {
        headers.push_str(&format!("X-Policy: {note}\n"));
    }
    if let Some(task) = task {
        label.push_str(&format!(" [{}]", clean(&task.key)));
        headers.push_str(&format!(
            "X-Task: {} · {} · P{} · {}\n",
            clean(&task.key),
            clean(&task.title),
            task.priority,
            clean(&dates(task))
        ));
    }
    if let Some(note) = &row.note {
        headers.push_str(&format!("X-Note: {}\n", clip(&clean(note), 400)));
    }
    if triage {
        label = summary.clone();
    }
    // The local summarizer returns the opening line. Avoid showing it three
    // times (index, headers and body) on the plain-text sample messages.
    headers.push_str(&format!("X-Label: {label}\n"));
    if !summary.is_empty()
        && !raw
            .split(|&b| b == b'\n')
            .any(|line| line.starts_with(summary.as_bytes()))
    {
        headers.push_str(&format!("X-Summary: {summary}\n"));
    }
    let trial = row.similarity_flag();
    if let Some((_, explanation)) = trial {
        headers.push_str(&format!("X-Trial: {explanation}\n"));
    }
    // A native split has room for only 22 subject columns. Keep one
    // badge in the index and the full explanation in the selected mail.
    let badge = if let Some((line, default)) = choice {
        let kind = if default { "default" } else { "staged" };
        let (action, input) = line.split_once(char::is_whitespace).unwrap_or((line, ""));
        headers.push_str(&format!("X-Action: {} ({kind})\n", clean(action)));
        if !input.is_empty() {
            headers.push_str(&format!("X-Input: {}\n", clip(&clean(input.trim()), 400)));
        }
        Some(index::triage_badge(line, default))
    } else {
        trial.map(|(badge, _)| badge)
    };
    let mut bytes = headers.into_bytes();
    if let Some(badge) = badge {
        append_flagged(&mut bytes, raw, badge);
    } else {
        bytes.extend_from_slice(raw);
    }
    bytes
}

impl App {
    pub(super) fn native_mail(&self) -> bool {
        self.reader == Reader::NeoMutt
            && matches!(self.mode, Mode::Triage | Mode::Mail)
            && self.preview.is_none()
            // Detail matches are highlighted in the reader that found them.
            && !(self.detail && self.motion.finding_text())
            && self.input.is_none()
            && self.triage.dialog.is_none()
            && self.bar_cursor.is_none()
            && self.vim_prefix.is_none()
            && self.motion.count == 0
            && !self.sidepane
            && !self.notice_error
            && !self.disconnected
            && self.message().is_some()
            // A mixed list must remain navigable as one list. Slack rows
            // have no MIME source to project into NeoMutt's Maildir.
            && self.messages().iter().all(|m| m.slack.is_none())
    }

    fn write_neomutt_rc(
        &self,
        root: &Path,
        selected: &str,
        (width, lines): (u16, u16),
    ) -> Result<Vec<Handoff>> {
        use std::fmt::Write;
        let mut rc = String::from(include_str!("neomutt.rc"));
        writeln!(rc, "set wrap={READING_COLUMNS} smart_wrap=yes markers=no").unwrap();
        if self.state.page.is_some() {
            rc.push_str("set display_filter='./reader prototype --dir .. pager-body'\n");
        }
        let mut picks = Vec::new();
        if self.monochrome {
            rc.push_str(MONO);
        } else {
            colors(
                &mut rc,
                &std::env::var("TERM").unwrap_or_default(),
                body::keywords(),
            );
        }
        let triage = self.mode == Mode::Triage;
        let mode = if triage { "Triage" } else { "Mail" };
        let sort = if triage { "date" } else { "threads" };
        let context = self.context();
        let status = if self.notice.is_empty() {
            self.live_notice()
        } else {
            self.notice.clone()
        };
        let status = if triage && status.is_empty() && self.triage_count() > 0 {
            ":apply  :clear".into()
        } else {
            status
        };
        let notice: String = status
            .chars()
            .filter(|c| c.is_ascii_alphanumeric() || matches!(c, ' ' | '-' | '.' | ':'))
            .take(55)
            .collect();
        let (sort, sort_aux) = if !triage && self.state.page.is_some() {
            ("reverse-date", "reverse-date")
        } else {
            (sort, "date")
        };
        writeln!(rc, "set sort={sort} sort_aux={sort_aux}").unwrap();
        let rows = (lines / 4).clamp(render::MIN_MAIL_ROWS, 10);
        // Keep the subject visible in a narrow split. Full metadata stays
        // in the selected message even where only a short label fits.
        let index = match width {
            0..55 => " %S  %[%d.%m]  %-12.12F  %s",
            55..75 => " %3C %S  %[%Y-%m-%d]  %-15.15F  %s",
            75..96 if triage => " %3C %S  %[%Y-%m-%d]  %-15.15F  %-22.22s │ %y",
            _ if triage => " %3C %S  %[%Y-%m-%d]  %-20.20F  %-32.32s │ %y",
            _ => " %3C %S  %[%Y-%m-%d]  %-20.20F  %s%*  %y",
        };
        writeln!(rc, "set index_format='{index}'").unwrap();
        let notice = if let Some(page) = &self.state.page {
            if triage {
                format!("Live  {notice}")
            } else {
                format!(
                    "{}-{}/{}  :older :newer  {notice}",
                    page.offset + 1,
                    page.offset + page.ids.len(),
                    page.total
                )
            }
        } else {
            notice
        };
        let label = if width >= 60 { "  NeoMutt  " } else { "" };
        writeln!(
            rc,
            "set status_format='  {mode} · {context}   %m total   {notice}   %>─{label}'"
        )
        .unwrap();
        if self.vim {
            rc.push_str(VIM_COMMON);
            let quit = if !self.workspace && width >= 100 {
                "  :q quit"
            } else {
                ""
            };
            let hints = pager_shortcuts(triage, false, width, self.state.page.is_some());
            let mut preview = String::from(VIM_PREVIEW);
            writeln!(preview, "set pager_index_lines={rows}").unwrap();
            writeln!(preview, "set pager_format='  {hints}{quit}%>  %C/%m  '").unwrap();
            bind_handoffs(
                &mut preview,
                &mut picks,
                Keymap::VimPreview,
                self.state.page.is_some(),
                triage,
                &self.preferences,
            );
            fs::write(root.join("preview.rc"), preview)?;
            let mut detail = String::from(VIM_DETAIL);
            let hints = pager_shortcuts(triage, true, width, self.state.page.is_some());
            writeln!(
                detail,
                "set pager_format='  {hints}{quit}%>  {mode}   %C/%m  '"
            )
            .unwrap();
            bind_handoffs(
                &mut detail,
                &mut picks,
                Keymap::VimDetail,
                self.state.page.is_some(),
                triage,
                &self.preferences,
            );
            fs::write(root.join("detail.rc"), detail)?;
            rc.push_str("source preview.rc\n");
            if self.detail {
                rc.push_str("source detail.rc\n");
            }
        } else {
            rc.push_str("bind index,pager <space> noop\n");
            let review = if triage { "W Apply all   " } else { "" };
            let toggle = if triage { "a archive" } else { "a triage" };
            let hint = if self.workspace {
                "F4 compare"
            } else {
                "Space m mode  Space c context  F4 compare"
            };
            writeln!(rc, "set pager_index_lines={rows}").unwrap();
            writeln!(rc, "set pager_format=' {mode}  %C/%m   {review}: action   j/k move   {toggle}   t task   {hint}   q quit%> NeoMutt '").unwrap();
            bind_handoffs(
                &mut rc,
                &mut picks,
                Keymap::Classic,
                self.state.page.is_some(),
                triage,
                &self.preferences,
            );
        }
        // NeoMutt may reorder the archive when threading it. Start on exactly
        // the selected message, using a local identifier unrelated to its headers.
        writeln!(
            rc,
            "push '<search>~h X-Pilot-ID:.*{selected}<enter><display-message>'"
        )
        .unwrap();
        fs::write(root.join("neomuttrc"), rc)?;
        Ok(picks)
    }

    pub(super) fn open_neomutt(&mut self, dir: &Path) -> Result<Option<KeyEvent>> {
        ensure!(!self.state.status.configured, "Use an offline pilot");
        // Keep the projection in the trial directory so detaching a workspace
        // also cleans it up if tmux ends the reader before TempDir can drop.
        let temp = tempfile::Builder::new()
            .prefix("mra-reader-")
            .permissions(fs::Permissions::from_mode(0o700))
            .tempdir_in(dir.canonicalize()?)?;
        let root = temp.path();
        let folder = root.join("Mail");
        for sub in ["cur", "new", "tmp"] {
            fs::create_dir_all(folder.join(sub))?;
        }
        let rows = self.messages();
        let originals = if self.state.page.is_some() {
            None
        } else {
            Some(mail::originals(dir, &rows)?)
        };
        let mut tokens = Vec::new();
        let mut pending = Vec::new();
        let mut selected = None;
        for (i, row) in rows.iter().enumerate() {
            let token = Uuid::new_v4().simple().to_string();
            let text;
            let raw = if let Some(originals) = &originals {
                &originals[i]
            } else {
                let marker;
                let body = if row.ignored {
                    "Ignored message"
                } else if let Some(body) = self.live_bodies.get(&row.mail.fingerprint) {
                    body
                } else {
                    pending.push((
                        token.clone(),
                        row.mail.id.clone(),
                        row.mail.fingerprint.clone(),
                    ));
                    marker = pager::marker(&token);
                    &marker
                };
                text = live_message(row, self.context(), body);
                &text
            };
            if row.mail.id == self.selected {
                selected = Some(token.clone());
            }
            let task = self
                .state
                .todos
                .iter()
                .find(|t| Some(&t.key) == row.issue.as_ref());
            let choice = self.triage_choice(row);
            let bytes = project(row, task, self.mode == Mode::Triage, choice, &token, raw);
            // Only style the temporary copy as read until Apply.
            let name = if row.unread() && choice.is_none() {
                format!("new/{token}")
            } else {
                format!("cur/{token}:2,S")
            };
            fs::write(folder.join(name), bytes)?;
            tokens.push((token, row.mail.id.clone()));
        }
        if self.state.page.is_some() {
            pager::install(root, &pending)?;
        }
        let picks = self.write_neomutt_rc(
            root,
            &selected.context("Selected message has moved")?,
            terminal::size()?,
        )?;
        run_pager(root, &folder, self.vim)?;
        if self.state.page.is_some() {
            pager::collect(root, &pending, &mut self.live_bodies)?;
        }
        for (i, pick) in picks.into_iter().enumerate() {
            let path = root.join(format!("pick-{i}"));
            if path.exists() {
                let bytes = fs::read(path)?;
                let token = selected_token(&bytes)?;
                self.selected = tokens
                    .into_iter()
                    .find(|(t, _)| t == token)
                    .context("Message outside this view")?
                    .1;
                self.select(dir, 0);
                if self.vim {
                    self.detail = pick.detail;
                }
                self.vim_prefix = pick.leader.then_some(' ');
                return Ok(Some(pick.key));
            }
        }
        Ok(None)
    }
}

fn run_pager(root: &Path, folder: &Path, vim: bool) -> Result<()> {
    let mut child = Command::new("neomutt");
    child.env_clear();
    if vim {
        // Avoid ncurses' one-second wait for a possible Alt sequence.
        child.env("ESCDELAY", "50");
    }
    for key in [
        "PATH",
        "TERM",
        "TERMINFO",
        "TERMINFO_DIRS",
        "COLORTERM",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
    ] {
        if let Some(value) = std::env::var_os(key) {
            child.env(key, value);
        }
    }
    child
        .args(["-n", "-R", "-F", "neomuttrc", "-f"])
        .arg(folder)
        .current_dir(root)
        .env("HOME", root)
        .env("TMPDIR", root)
        .env("XDG_CONFIG_HOME", root)
        .env("XDG_CACHE_HOME", root)
        // The bundled pager honors this floor. A stock NeoMutt ignores it.
        .env(
            "MRASSISTANT_NEOMUTT_MIN_ROWS",
            render::MIN_MAIL_ROWS.to_string(),
        );
    let result = run_terminal(&mut child);
    ensure!(result.context("Start neomutt")?.success(), "NeoMutt failed");
    Ok(())
}

fn selected_token(bytes: &[u8]) -> Result<&str> {
    let mut refs = bytes
        .split(|&b| b == b'\n')
        .filter_map(|line| line.strip_prefix(b"X-Pilot-ID: "));
    let token = std::str::from_utf8(refs.next().context("Missing selected message")?)?.trim_end();
    ensure!(refs.next().is_none(), "Choose one message");
    Ok(token)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn excluded_matches_have_their_own_policy_header() {
        let mut app = super::super::display_tests::reader();
        let row = &mut app.state.messages[0];
        let projected = |mail: &Message| {
            String::from_utf8(project(mail, None, false, None, "token", b"\n")).unwrap()
        };
        assert!(!projected(row).contains("X-Policy:"));
        row.excluded_contexts.push("studio".into());
        let output = projected(row);
        assert!(output.contains("X-Context: pilot\n"));
        assert!(
            output.contains("X-Policy: Additional matches (excluded by strict policy) · studio\n")
        );
        assert!(include_str!("neomutt.rc").contains("X-Context: X-Policy:"));
    }

    #[test]
    fn trial_flag_is_visible_in_the_projected_subject_and_pager_only() {
        let mut app = display_tests::reader();
        let row = &mut app.state.messages[0];
        let projected = |mail: &Message| {
            let raw = live_message(mail, "pilot", "text");
            String::from_utf8(project(mail, None, false, None, "token", &raw)).unwrap()
        };
        assert!(!projected(row).contains("X-Trial:"));
        row.similar_ignored = true;
        let message = projected(row);
        assert!(message.contains("Subject: [Similar] Desk delivery\n"));
        assert!(message.contains("X-Trial: Matches an example"));
        assert_eq!(row.mail.subject, "Desk delivery");
        assert!(include_str!("neomutt.rc").contains("Subject: X-Trial:"));
    }

    #[test]
    fn native_triage_flags_leave_mime_and_original_subjects_untouched() {
        let app = display_tests::reader();
        let row = &app.state.messages[0];
        let raw = b"From: Desk\r\nsUBJECT: Test\r\n continued\r\n\r\nSubject: Body\r\n\xff";
        let bytes = project(
            row,
            None,
            true,
            Some(("needs-reply Thursday", false)),
            "token",
            raw,
        );
        assert!(bytes.ends_with(
            b"From: Desk\r\nSubject: [Reply] Test\r\n continued\r\n\r\nSubject: Body\r\n\xff"
        ));
        let headers = String::from_utf8_lossy(&bytes);
        assert!(headers.contains("X-Action: needs-reply (staged)\nX-Input: Thursday\n"));
        assert_eq!(selected_token(&bytes).unwrap(), "token");
        let bytes = project(
            row,
            None,
            true,
            Some(("ignore", false)),
            "token",
            b"\nSubject: Body\n",
        );
        assert!(bytes.ends_with(b"Subject: [Ignore] (no subject)\n\nSubject: Body\n"));
        assert!(project(row, None, true, None, "token", raw).ends_with(raw));
    }

    #[test]
    fn native_similarity_default_retains_its_reason() {
        let mut app = display_tests::reader();
        let row = &mut app.state.messages[0];
        row.similar_ignored = true;
        let raw = live_message(row, "pilot", "text");
        let bytes = project(row, None, true, Some(("ignore", true)), "token", &raw);
        let text = String::from_utf8(bytes).unwrap();
        assert!(text.contains("Subject: [~Ignore] Desk delivery\n"));
        assert!(text.contains("X-Action: ignore (default)\n"));
        assert!(text.contains("X-Trial: Matches an example"));
        assert!(include_str!("neomutt.rc").contains("X-Action: X-Input:"));
    }

    #[test]
    fn keywords_cannot_supply_a_regex_or_neomutt_command() {
        assert_eq!(literal_keyword("A+B"), r"\141\134\053\142");
        let term = "\"; `printf bogus` $HOME # \\ [.*]\n";
        let encoded = literal_keyword(term);
        assert!(encoded.as_bytes().chunks(4).all(|part| {
            part.len() == 4
                && part[0] == b'\\'
                && part[1..].iter().all(|n| (b'0'..=b'7').contains(n))
        }));
        let mut rc = String::new();
        colors(&mut rc, "screen-256color", &[term.into()]);
        assert_eq!(rc.matches(&encoded).count(), 2);
        assert!(rc.contains("color normal color252 color16"));
        assert!(rc.contains("color indicator color255 color239"));
        let mut basic = String::new();
        colors(&mut basic, "screen", &[term.into()]);
        assert!(!basic.contains("color16"));
        assert!(!basic.contains(&encoded));
    }

    #[test]
    fn apply_is_available_in_every_native_triage_layout_only() {
        for triage in [true, false] {
            for map in [Keymap::VimPreview, Keymap::VimDetail, Keymap::Classic] {
                let mut picks = Vec::new();
                let mut rc = String::new();
                let detail = matches!(map, Keymap::VimDetail);
                let vim = !matches!(map, Keymap::Classic);
                bind_handoffs(
                    &mut rc,
                    &mut picks,
                    map,
                    true,
                    triage,
                    &Preferences::default(),
                );
                let handoff = |ch| {
                    picks.iter().any(|pick| {
                        !pick.leader && pick.detail == detail && pick.key == Key::Char(ch).into()
                    })
                };
                assert_eq!(handoff('W'), triage);
                assert_eq!(rc.contains("macro index W "), triage && !detail);
                assert_eq!(rc.contains("macro pager W "), triage);
                assert_eq!(handoff('A'), triage);
                assert_eq!(handoff('X'), triage);
                assert_eq!(handoff('R'), triage && vim);
                assert_eq!(
                    pager_shortcuts(triage, detail, 80, true).contains("W Apply"),
                    triage
                );
            }
        }
        assert!(pager_shortcuts(true, false, 80, true).contains("A Acknowledge  R Reply"));
        assert!(!pager_shortcuts(false, false, 135, false).contains("A Acknowledge"));
        assert_eq!(
            pager_shortcuts(true, false, 55, true),
            "W Apply all  : Action  ? More"
        );
        assert!(pager_shortcuts(false, true, 96, true).contains("U Links"));
        assert!(!pager_shortcuts(false, true, 96, false).contains("U Links"));
    }

    #[test]
    fn vim_handoffs_distinguish_notes_from_session_insert_and_offer_search_in_both_views() {
        let mut picks = Vec::new();
        bind_handoffs(
            &mut String::new(),
            &mut picks,
            Keymap::VimPreview,
            true,
            true,
            &Preferences::default(),
        );
        bind_handoffs(
            &mut String::new(),
            &mut picks,
            Keymap::VimDetail,
            true,
            true,
            &Preferences::default(),
        );
        for detail in [false, true] {
            let has = |ch, leader| {
                picks.iter().any(|pick| {
                    pick.detail == detail
                        && pick.leader == leader
                        && pick.key == Key::Char(ch).into()
                })
            };
            assert!(has('i', false) && has('i', true));
            assert!(has('A', false) && has('R', false));
            assert!(has('/', false));
            for ch in ['n', 'N', 'q'] {
                assert_eq!(has(ch, false), !detail);
            }
        }
    }

    #[test]
    fn handoff_requires_a_single_identifier_even_with_binary_mime() {
        assert_eq!(
            selected_token(b"X-Pilot-ID: row1\r\nSubject: Demo\r\n\r\n\xff").unwrap(),
            "row1"
        );
        assert!(selected_token(b"Subject: Demo\n\n").is_err());
        assert!(selected_token(b"X-Pilot-ID: row1\n\nX-Pilot-ID: row2\n").is_err());
    }
}
