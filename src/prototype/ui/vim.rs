//! Optional reader navigation. Neither the command editor nor Session sees these mappings.
use super::*;
use std::cell::Cell;

#[derive(Default)]
pub(super) struct Motion {
    pub(super) count: u16,
    // Captured at paint time, so scrolling follows resizes and split panes.
    viewport: Cell<(Rect, u16)>,
    task_query: String,
    ledger_query: String,
    mail_query: String,
    find: String,
    hit: Option<(usize, usize)>,
}

#[derive(Clone, Copy)]
enum Leader {
    Context,
    Mode,
    Preview,
    Split,
    Insert,
    Help,
}

const LEADERS: &[(char, Leader, &str)] = &[
    ('c', Leader::Context, "Context"),
    ('m', Leader::Mode, "Mode"),
    ('u', Leader::Preview, "Update preview"),
    ('s', Leader::Split, "Toggle split"),
    ('i', Leader::Insert, "Insert into Session"),
    ('?', Leader::Help, "Help"),
];

// The NeoMutt macros, dispatcher and in-app guide share the same leader keys.
pub(super) fn leaders() -> impl Iterator<Item = (char, &'static str)> {
    LEADERS.iter().map(|&(key, _, label)| (key, label))
}

fn wrapped(lines: Vec<Line<'static>>) -> Paragraph<'static> {
    Paragraph::new(lines).wrap(Wrap { trim: false })
}

// Match positions are sorted. If the selection has moved off a match,
// continue from its new position, wrapping at either end.
pub(super) fn next_match<T: Ord>(
    hits: &[T],
    current: Option<T>,
    reverse: bool,
    count: usize,
) -> Result<usize> {
    let n = hits.len();
    ensure!(n > 0, "No matches");
    Ok(if reverse {
        let start = current.map_or(n, |c| hits.partition_point(|p| *p < c));
        (start + n - count % n) % n
    } else {
        let start = current.map_or(0, |c| hits.partition_point(|p| *p <= c));
        (start + count - 1) % n
    })
}

impl Motion {
    pub(super) fn finding_text(&self) -> bool {
        !self.find.is_empty()
    }

    pub(super) fn clear_detail(&mut self) {
        self.hit = None;
        self.find.clear();
    }

    pub(super) fn find_lines(
        &mut self,
        mut lines: Vec<Line<'static>>,
        area: Rect,
        query: Option<String>,
        reverse: bool,
        count: usize,
    ) -> Result<(u16, String)> {
        if let Some(query) = query {
            self.find = query.to_lowercase();
            self.hit = None;
        }
        let query = &self.find;
        ensure!(!query.is_empty(), "Use / to find text");
        let mut hits = Vec::new();
        for (row, line) in lines.iter().enumerate() {
            let text = line.to_string().to_lowercase();
            hits.extend(
                text.match_indices(query.as_str())
                    .map(|(start, _)| (row, start)),
            );
        }
        let i = next_match(&hits, self.hit, reverse, count)?;
        let (hit, start) = hits[i];
        self.hit = Some(hits[i]);
        // Locate the match even if it is deep inside a wrapped paragraph.
        lines.truncate(hit + 1);
        let text = lines[hit].to_string().to_lowercase();
        lines[hit] = Line::from(text[..start + query.len()].to_owned());
        let row = wrapped(lines).line_count(area.width).saturating_sub(1);
        let scroll = row
            .saturating_sub(usize::from(area.height / 3))
            .min(u16::MAX as usize);
        Ok((scroll as u16, format!("Match {} of {}", i + 1, hits.len())))
    }

    pub(super) fn highlight(&self, lines: &mut [Line<'static>]) {
        let Some((row, start)) = self.hit else { return };
        let Some(line) = lines.get_mut(row) else {
            return;
        };
        if !line
            .to_string()
            .to_lowercase()
            .get(start..)
            .is_some_and(|s| s.starts_with(&self.find))
        {
            return;
        }
        // Search offsets refer to lowercase text. Advance by whole graphemes
        // in the original spans so a length-changing lowercase never splits UTF-8.
        let mut offset = 0;
        let end = start + self.find.len();
        for span in std::mem::take(&mut line.spans) {
            let mut begin = None;
            let mut finish = 0;
            for (i, glyph) in span.content.grapheme_indices(true) {
                let next = offset + glyph.to_lowercase().len();
                if offset < end && next > start {
                    begin.get_or_insert(i);
                    finish = i + glyph.len();
                }
                offset = next;
            }
            if let Some(begin) = begin {
                let text = &span.content;
                line.push_span(Span::styled(text[..begin].to_owned(), span.style));
                line.push_span(Span::styled(
                    text[begin..finish].to_owned(),
                    span.style.reversed(),
                ));
                line.push_span(Span::styled(text[finish..].to_owned(), span.style));
            } else {
                line.push_span(span);
            }
        }
    }
}

impl App {
    fn leader_labels(&self) -> impl Iterator<Item = (char, &'static str)> {
        let live = self.state.page.is_some();
        let vibe = self.vibe();
        let pod = self.pod_session();
        let session = self.policy().has("Session");
        leaders()
            .filter(move |(key, _)| session || !matches!(key, 'i' | 's'))
            .map(move |(key, name)| {
                (
                    key,
                    if live && key == 'u' {
                        "Update context"
                    } else if pod && key == 'i' {
                        "Stage for Session"
                    } else if vibe && key == 'i' {
                        "Stage for Vibe"
                    } else {
                        name
                    },
                )
            })
    }

    pub(super) fn quit_reader(&self) -> Result<bool> {
        if self.workspace {
            // Detaching wakes the launcher, which owns all private workspace processes.
            let status = Command::new("tmux")
                .args(["detach-client", "-s", "pilot"])
                .stderr(Stdio::null())
                .status()?;
            ensure!(status.success(), "Cannot detach workspace · use Ctrl-w d");
        }
        Ok(true)
    }

    pub(super) fn leader(&mut self, dir: &Path, key: Key) -> Result<()> {
        let Some(&(_, action, _)) = LEADERS.iter().find(|(k, ..)| key == Key::Char(*k)) else {
            return Ok(());
        };
        match action {
            Leader::Context => self.open_bar(true),
            Leader::Mode => self.open_bar(false),
            Leader::Preview => {
                self.preview(dir)?;
                self.scroll = 0;
            }
            Leader::Split => {
                ensure!(
                    self.policy().has("Session"),
                    "This context has no provisioned session"
                );
                ensure!(
                    self.workspace,
                    "Start with --workspace to split with Session"
                );
                let status = Command::new("tmux")
                    .args(["resize-pane", "-Z", "-t", &std::env::var("TMUX_PANE")?])
                    .stderr(Stdio::null())
                    .status()?;
                ensure!(status.success(), "Cannot toggle the Session pane");
            }
            Leader::Insert => self.insert_selection()?,
            Leader::Help => self.help(),
        }
        Ok(())
    }

    pub(super) fn vim_prompt(&self, width: usize) -> Option<String> {
        match self.vim_prefix {
            Some(' ') => {
                let mut hints = String::new();
                for (key, label) in self.leader_labels() {
                    let extra = format!("{key} {label}");
                    if hints.width() + extra.width() + 3 <= width {
                        if !hints.is_empty() {
                            hints.push_str("   ");
                        }
                        hints.push_str(&extra);
                    }
                }
                Some(hints)
            }
            Some('z') if width < 60 => Some("za toggle  zo/zc  zR/zM all".into()),
            Some('z') => Some("za toggle   zo open   zc close   zR open all   zM close all".into()),
            Some('g') => Some("gg first   Esc cancel".into()),
            _ if self.motion.count > 0 => Some(format!("{} · motion", self.motion.count)),
            _ => None,
        }
    }

    pub(super) fn vim_shortcuts(&self) -> &'static [&'static str] {
        if self.mode == Mode::Ledger && self.finance_context() && !self.detail {
            return if self.focus_mail {
                &["h Documents", "l View", "i Note", ": Action"]
            } else {
                &["l Mail", "/ Find", ":filter", "Enter View"]
            };
        }
        if !self.detail && !self.workspace && self.state.slack_preview {
            match self.mode {
                Mode::Triage if self.message().is_some() => {
                    return &[
                        "A Acknowledge",
                        "R Reply task",
                        "x Ignore",
                        ": Action",
                        "l View",
                        "/ Search",
                        ":config",
                    ];
                }
                Mode::Triage => return &[":config", "a Mail"],
                Mode::Task if self.task_focus() => {
                    return &["l Messages", "i Note", "x Status", ":attach"];
                }
                _ => (),
            }
        }
        if self.workspace {
            if self.detail {
                return &["j/k Scroll", "h Back", "/ Find", ": Action"];
            }
            if self.focus_mail {
                return if self.mode == Mode::Ledger {
                    &["h Orders", "l View", "i Note", ": Action"]
                } else {
                    &["h Tasks", "l View", "i Note", ": Action"]
                };
            }
            return match self.mode {
                Mode::Triage if self.message().is_none() => &["a Mail", "r Refresh"],
                Mode::Triage => &["A Acknowledge", "R Reply", "x Ignore", ": Action"],
                Mode::Mail => &["/ Search", "l View", ": Action"],
                Mode::Task if self.folded_project().is_some() => &["l Open", "zR Open all"],
                Mode::Task if self.todo().is_none() => &["o New task", "r Refresh"],
                Mode::Task if self.linked().is_empty() => {
                    &["l View", "i Note", "x Status", ": Action"]
                }
                Mode::Task => &["l Mail", "i Note", "x Status", ": Action"],
                Mode::Ledger => &["l Mail", "za Items", ":filter", ": Action"],
                Mode::Briefing => &["l Task", "x Done", ":filter", ": Action"],
                Mode::Calendar => &["←/→ Day", "T Today", "Enter View", ": Action"],
                Mode::Outbox => &["l View", "/ Find", "r Refresh"],
            };
        }
        if self.detail {
            &["j/k scroll", "h back", "J/K move", "/ find"]
        } else if self.mode.global() {
            self.overview_hints()
        } else if self.ledger_focus() && self.state.page.is_some() {
            &["l mail", "za items", ":filter", "/ find", ":ack-reminder"]
        } else if self.ledger_focus() {
            &["l mail", "za items", ":filter", "/ find", ":invoice"]
        } else if self.focus_mail && self.mode == Mode::Ledger {
            &["h orders", "l view", "i note", ": links"]
        } else if self.focus_mail {
            &["h tasks", "l view", "i note", ": links"]
        } else if self.folded_project().is_some() {
            &["l open", "j/k move", "zR open all"]
        } else if self.task_focus() && self.state.page.is_some() {
            &[
                "l open",
                "za fold",
                "i note",
                "o new",
                "x status",
                ":deadline",
                ":schedule",
            ]
        } else if self.task_focus() {
            &[
                "l open", "za fold", "i note", "o new", "x status", ":window", ":block",
            ]
        } else {
            &["j/k move", "l view", ": action", "/ search", "Space m/c"]
        }
    }

    pub(super) fn scroll_by(&mut self, delta: i32) {
        let (_, max) = self.motion.viewport.get();
        self.scroll = (i32::from(self.scroll.min(max)) + delta).clamp(0, i32::from(max)) as u16;
    }

    fn jump(&mut self, dir: &Path, bottom: bool, count: u16) {
        if !self.detail && self.preview.is_none() {
            let last = bottom && count == 0;
            self.select(dir, if last { isize::MAX } else { -isize::MAX });
            if count > 1 {
                self.select(dir, (count - 1) as isize);
            }
            self.scroll = 0;
            return;
        }
        let (_, max) = self.motion.viewport.get();
        self.scroll = if count > 0 {
            (count - 1).min(max)
        } else if bottom {
            max
        } else {
            0
        };
    }

    pub(super) fn vim_key(&mut self, dir: &Path, key: KeyEvent) -> Result<bool> {
        use Key::Char as C;
        let prefix = self.vim_prefix.take();
        let count = std::mem::take(&mut self.motion.count);
        let times = count.max(1);
        let ctrl = key.modifiers.contains(KeyModifiers::CONTROL);
        let code = key.code;
        let overlay = self.preview.is_some();
        let expanded = self.detail || overlay;
        if key
            .modifiers
            .intersects(KeyModifiers::ALT | KeyModifiers::SUPER)
        {
            return Ok(false);
        }
        if code == Key::Esc && (prefix.is_some() || count != 0) {
            return Ok(false);
        }
        if ctrl && !matches!(code, C('u' | 'd' | 'g')) {
            return Ok(false);
        }
        if let Some(prefix) = prefix {
            match (prefix, code) {
                (' ', _) if !ctrl => self.leader(dir, code)?,
                ('z', C(ch @ ('a' | 'o' | 'c' | 'R' | 'M')))
                    if (self.task_focus() || self.order_focus()) && !expanded && !ctrl =>
                {
                    if self.ledger_focus() {
                        self.fold_orders(ch);
                        self.select(dir, 0);
                    } else {
                        self.fold_tasks(dir, ch);
                    }
                }
                ('g', C('g')) if !ctrl => self.jump(dir, false, count),
                _ => (),
            }
            return Ok(false);
        }
        match code {
            C(ch @ '0'..='9') if !ctrl => {
                self.motion.count = count
                    .saturating_mul(10)
                    .saturating_add(ch as u16 - '0' as u16);
            }
            C('g') if ctrl => return self.reader_key(dir, key),
            C('d' | 'u') if ctrl => {
                let height = self.motion.viewport.get().0.height;
                let rows = (height / 2).max(1).saturating_mul(times);
                self.scroll_by(if code == C('d') {
                    rows.into()
                } else {
                    -i32::from(rows)
                });
            }
            C('g') => {
                self.vim_prefix = Some('g');
                self.motion.count = count;
            }
            C('G') => self.jump(dir, true, count),
            C('j' | 'k') | Key::Down | Key::Up if expanded => {
                self.scroll_by(if matches!(code, C('j') | Key::Down) {
                    times.into()
                } else {
                    -i32::from(times)
                });
            }
            Key::PageDown | Key::PageUp => {
                let rows = self
                    .motion
                    .viewport
                    .get()
                    .0
                    .height
                    .saturating_sub(1)
                    .max(1)
                    .saturating_mul(times);
                self.scroll_by(if code == Key::PageDown {
                    rows.into()
                } else {
                    -i32::from(rows)
                });
            }
            C('h' | ':') if overlay => {
                if code == C(':') {
                    self.begin("")?;
                }
                return self.reader_key(dir, Key::Esc.into());
            }
            _ if overlay => return self.reader_key(dir, key),
            C('z') if (self.task_focus() || self.order_focus()) && !expanded => {
                self.vim_prefix = Some('z')
            }
            C('j' | 'J' | 'k' | 'K') | Key::Down | Key::Up => {
                let delta = if matches!(code, C('j' | 'J') | Key::Down) {
                    times as isize
                } else {
                    -(times as isize)
                };
                self.select(dir, delta);
                self.motion.hit = None;
                self.scroll = 0;
                if self.folded_project().is_some() {
                    self.detail = false;
                }
            }
            C('l') | Key::Enter | Key::Tab | Key::BackTab if self.folded_project().is_some() => {
                self.fold_tasks(dir, 'o')
            }
            C('l') if self.mode.global() => self.open_overview_task(dir)?,
            Key::Enter if self.mode.global() => {
                self.detail = !self.detail;
                self.motion.clear_detail();
                self.scroll = 0;
            }
            C('l') if self.detail => (),
            C('l') if (self.task_focus() || self.ledger_focus()) && !self.linked().is_empty() => {
                self.focus_mail = true;
                self.scroll = 0;
            }
            C('l') | Key::Enter => {
                if (self.task_focus() && self.todo().is_some())
                    || self.message().is_some()
                    || self.detail
                {
                    self.detail = !self.detail;
                    self.motion.clear_detail();
                    self.scroll = 0;
                }
            }
            C('h' | 'q') | Key::Esc => {
                if self.detail {
                    self.detail = false;
                    self.motion.clear_detail();
                } else if self.focus_mail {
                    self.focus_mail = false;
                } else if self.can_return() {
                    self.return_from_link(dir)?;
                } else if !self.search.text.is_empty() {
                    self.search(dir, String::new())?;
                } else if self.sidepane {
                    self.sidepane = false;
                } else if code == C('q') {
                    if self.mode != self.default_view() {
                        self.mode(self.default_view())?;
                        self.select(dir, 0);
                    } else {
                        self.notice = "Use :q Enter to quit".into();
                    }
                }
                self.scroll = 0;
            }
            C('?') => self.help(),
            C('R') if self.mode == Mode::Triage => {
                ensure!(
                    self.completions().contains(&"needs-reply"),
                    "Select a message first"
                );
                if self.repeats_choice("needs-reply", "") {
                    self.clear_choice()?;
                } else {
                    self.begin("needs-reply ")?;
                }
            }
            C('i') => return self.reader_key(dir, KeyEvent::new(C('e'), KeyModifiers::NONE)),
            C('o') if self.task_focus() => self.begin("new-task ")?,
            C('n' | 'N') => self.repeat_find(dir, code == C('N'), times as usize, false)?,
            _ => return self.reader_key(dir, key),
        }
        Ok(false)
    }

    pub(super) fn find_here(&mut self, dir: &Path, query: String) -> Result<()> {
        let empty = query.is_empty();
        if self.mode == Mode::Outbox && self.preview.is_none() {
            return self.outbox_find(query);
        }
        if self.preview.is_some() {
            self.preview_motion.clear_detail();
            if !empty {
                self.preview_motion.find = query;
                self.repeat_find(dir, false, 1, true)?;
            }
            return Ok(());
        }
        if self.mode.global() && !self.detail {
            self.scroll = 0;
            return self.overview_find(Some(&query), false);
        }
        if self.detail {
            self.motion.find = query;
            self.motion.hit = None;
        } else if self.ledger_focus() {
            self.motion.ledger_query = query;
        } else if self.task_focus() {
            self.motion.task_query = query;
        } else {
            self.motion.mail_query = query;
        }
        if empty {
            return Ok(());
        }
        self.repeat_find(dir, false, 1, true)
    }

    pub(super) fn repeat_find(
        &mut self,
        dir: &Path,
        reverse: bool,
        count: usize,
        first: bool,
    ) -> Result<()> {
        if let Some(preview) = &self.preview {
            let (area, max) = self.motion.viewport.get();
            let (scroll, notice) = self.preview_motion.find_lines(
                preview.lines(self, area.width),
                area,
                None,
                reverse,
                count,
            )?;
            self.scroll = scroll.min(max);
            self.notice = notice;
            return Ok(());
        }
        if self.detail {
            return self.find_in_detail(reverse, count);
        }
        if self.mode.global() {
            for _ in 0..count {
                self.overview_find(None, reverse)?;
            }
            self.scroll = 0;
            return Ok(());
        }
        if self.ledger_focus() {
            self.search_ledger(&self.motion.ledger_query.clone(), reverse, count, first)?;
            self.select(dir, 0);
            return Ok(());
        }
        let rows: Vec<(&str, bool)> = if self.task_focus() {
            let query = &self.motion.task_query;
            ensure!(!query.is_empty(), "Use / to find a task");
            self.tasks()
                .into_iter()
                .map(|t| (t.key.as_str(), t.matches_text(query)))
                .collect()
        } else {
            let query = Search {
                text: self.motion.mail_query.clone(),
                ..Default::default()
            };
            ensure!(
                if self.mode != Mode::Mail {
                    !query.text.is_empty()
                } else {
                    !self.search.text.is_empty()
                },
                "Use / to search first"
            );
            self.messages()
                .into_iter()
                .map(|m| {
                    (
                        m.mail.id.as_str(),
                        self.mode == Mode::Mail || query.matches(m),
                    )
                })
                .collect()
        };
        let current = if self.task_focus() {
            self.task.as_str()
        } else if self.focus_mail {
            self.linked()
        } else {
            &self.selected
        };
        let hits: Vec<_> = rows
            .iter()
            .enumerate()
            .filter_map(|(i, (_, matched))| matched.then_some(i))
            .collect();
        let position = if first {
            None
        } else {
            rows.iter().position(|(key, _)| *key == current)
        };
        let index = next_match(&hits, position, reverse, count)?;
        let target = rows[hits[index]].0.to_owned();
        self.notice = format!("Match {} of {}", index + 1, hits.len());
        if self.task_focus() {
            self.task = target;
        } else if self.focus_mail {
            self.remember_linked(target);
        } else {
            self.selected = target;
        }
        self.select(dir, 0);
        self.scroll = 0;
        Ok(())
    }

    fn find_in_detail(&mut self, reverse: bool, count: usize) -> Result<()> {
        let (area, max) = self.motion.viewport.get();
        let lines = if self.mode.global() {
            self.overview_lines(area)
        } else if self.ledger_focus() {
            self.ledger_lines(area)
        } else if self.task_focus() {
            self.task_detail(
                self.todo()
                    .ok_or_else(|| anyhow::anyhow!("Select a task first"))?,
                area,
            )
        } else {
            self.message_lines(false, area.width.into())
        };
        let (scroll, notice) = self.motion.find_lines(lines, area, None, reverse, count)?;
        self.scroll = scroll.min(max);
        self.notice = notice;
        Ok(())
    }

    pub(super) fn focused_text(
        &self,
        frame: &mut Frame,
        area: Rect,
        mut lines: Vec<Line<'static>>,
    ) {
        if !self.vim
            && !self.detail
            && self.preview.is_none()
            && self.mode != Mode::Ledger
            && !self.mode.global()
            && self.pending_draft().is_none()
        {
            frame.render_widget(wrapped(lines).scroll((self.scroll, 0)), area);
            return;
        }
        if self.preview.is_some() {
            self.preview_motion.highlight(&mut lines);
        } else if self.detail {
            self.motion.highlight(&mut lines);
        }
        let text = wrapped(lines);
        let max = text
            .line_count(area.width)
            .saturating_sub(area.height.into())
            .min(u16::MAX as usize) as u16;
        self.motion.viewport.set((area, max));
        frame.render_widget(text.scroll((self.scroll.min(max), 0)), area);
    }
}
