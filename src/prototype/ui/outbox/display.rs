//! The Outbox view and standalone review share the mail list and reading geometry.
use super::*;
use ratatui::widgets::ListItem;

fn state(m: &Message) -> (&'static str, Color) {
    let reply = m.reply.as_ref().unwrap();
    match reply.state.as_str() {
        "ready" if m.mail.from.is_empty() => ("No sender", theme::WHEN),
        "ready" if m.route == "confirmation-requested" => ("Review", theme::KEY),
        "ready" => ("Draft", theme::LABEL),
        "sent" => ("Sent", theme::REQUEST),
        "unknown" => ("Uncertain", theme::ERROR),
        "failed" => ("Failed", theme::ERROR),
        _ => (reply.status().1, theme::WHEN),
    }
}

fn row(i: usize, m: &Message, width: usize) -> ListItem<'static> {
    let (label, color) = state(m);
    let mut line = Line::from(vec![
        index::sequence(i, width).fg(theme::QUIET),
        index::column(label, 10).fg(color).bold(),
    ]);
    if width >= 45 {
        let date = index::date(&m.mail.date, width < 70);
        line.push_span(format!("{date}  ").fg(theme::QUIET));
    }
    let to = clean(&m.mail.to);
    let recipient = if to.is_empty() { "—" } else { &to };
    if width >= 32 {
        let space = width.saturating_sub(line.width());
        let size = (space * 2 / 5).min(32);
        line.push_span(index::column(recipient, size));
        line.push_span("  ");
    }
    let subject = clean(&m.mail.subject);
    let subject = if subject.is_empty() {
        "(no subject)"
    } else {
        &subject
    };
    let space = width.saturating_sub(line.width());
    let task = m
        .issue
        .as_ref()
        .map(|t| format!("  [{}]", clean(t)))
        .filter(|t| space >= t.width() + 28);
    let available = space - task.as_ref().map_or(0, |t| t.width());
    line.spans
        .extend(body::highlight(&index::column(subject, available)));
    if let Some(task) = task {
        line.push_span(task.fg(theme::LABEL));
    }
    ListItem::new(line)
}

fn delivery(frame: &mut Frame, pane: Rect, m: &Message) {
    let reply = m.reply.as_ref().unwrap();
    let (_, color) = state(m);
    let status = match reply.state.as_str() {
        "ready" if m.mail.from.is_empty() => "Choose a sender",
        "ready" if m.route == "confirmation-requested" => "Review requested",
        "ready" => "Draft · not sent",
        "unknown" => "Delivery uncertain",
        "sent" => "Accepted by SMTP",
        _ => reply.status().1,
    };
    let mut lines = vec![
        Line::from("Delivery".fg(theme::LABEL)),
        Line::from(status.fg(color).bold()),
    ];
    if let Some(problem) = &reply.problem {
        lines.push(Line::from(clean(problem).fg(theme::ERROR)));
    }
    if let Some(task) = &m.issue {
        lines.push(Line::default());
        lines.push(header("Task", task));
    }
    lines.push(Line::default());
    let kind = if reply.source.is_empty() {
        "New message"
    } else {
        "Reply"
    };
    lines.push(Line::from(kind.fg(theme::LABEL)));
    lines.push(Line::from(clean(&m.mail.date).fg(theme::QUIET)));
    frame.render_widget(Paragraph::new(lines).wrap(Wrap { trim: false }), pane);
}

fn with_body(
    mut lines: Vec<Line<'static>>,
    m: &Message,
    reader: Rect,
    preview: bool,
) -> Vec<Line<'static>> {
    lines.push(header("Subject", &m.mail.subject));
    let inset = render::inset(reader);
    let indent = " ".repeat(usize::from(inset.x - reader.x));
    if preview {
        for line in &mut lines {
            line.spans.insert(0, indent.clone().into());
        }
    }
    lines.push(Line::from(indent + &"─".repeat(inset.width.into())).fg(theme::RULE));
    lines.extend(body::lines(&m.reply.as_ref().unwrap().body));
    lines
}

fn preview(frame: &mut Frame, area: Rect, m: &Message) -> (Rect, Vec<Line<'static>>) {
    let wide = render::has_status_pane(area);
    let mut area = area;
    if wide {
        let (reader, panel) = render::status_pane(frame, area);
        delivery(frame, panel, m);
        area = reader;
    }
    let reader = render::reading_column(area);
    (reader, preview_lines(m, reader, wide))
}

pub(super) fn preview_lines(m: &Message, reader: Rect, wide: bool) -> Vec<Line<'static>> {
    let reply = m.reply.as_ref().unwrap();
    let mut lines = Vec::new();
    if !wide {
        if let Some(problem) = &reply.problem {
            lines.push(Line::from(clean(problem).fg(theme::ERROR)));
        }
        if reply.state == "sent" {
            lines.push(header("Date", &m.mail.date));
        }
    }
    lines.extend(reply.addresses(m));
    with_body(lines, m, reader, true)
}

impl Outbox {
    fn summary(&self) -> String {
        let mut counts = [0; 5];
        for m in &self.rows {
            let group = match m.reply.as_ref().unwrap().state.as_str() {
                "ready" | "pending" => 0,
                "queued" | "sending" => 1,
                "failed" => 2,
                "sent" => 4,
                _ => 3,
            };
            counts[group] += 1;
        }
        let drafts = if counts[0] == 1 { "draft" } else { "drafts" };
        counts
            .into_iter()
            .zip([drafts, "in progress", "failed", "uncertain", "sent"])
            .filter(|(count, _)| *count > 0)
            .map(|(count, name)| format!("{count} {name}"))
            .collect::<Vec<_>>()
            .join("   ")
    }

    fn title(&self, frame: &mut Frame, area: Rect, context: Option<&str>, mono: bool) {
        let style = if mono {
            Style::new().reversed()
        } else {
            Style::new()
                .fg(theme::KEY)
                .bg(theme::TAB)
                .bold()
                .underlined()
        };
        let label = match &self.view {
            View::Browse if self.unavailable.is_some() => "Outbox unavailable",
            View::Browse | View::Search(_) => "Outbox",
            View::Sender(_) => "Outbox · Choose From",
            View::Contact(_) => "Outbox · Contact preferences",
            View::Notes(review) if review.proposed() => "Outbox · Model suggestion",
            View::Notes(_) => "Outbox · Recipient notes",
            View::Directory(_) => "Outbox · Recipient files",
            View::Help => "Outbox · Shortcuts",
            View::Confirm(edit) if matches!(edit.action.as_str(), "edit" | "cc") => {
                "Outbox · Unconfirmed edit"
            }
            View::Confirm(edit) if edit.action == "discard" => "Outbox · Discard draft?",
            View::Confirm(_) => "Outbox · Review send",
        };
        let Some(context) = context else {
            frame.render_widget(
                Paragraph::new(format!("  {label}")).style(render::bar(mono)),
                area,
            );
            return;
        };
        let width = usize::from(area.width);
        let context = clean(context);
        let prefix = "  Context   │ ";
        let compact = prefix.width() + context.width() + label.width() + 5 > width;
        let (prefix, label) = if compact {
            ("", label.strip_prefix("Outbox · ").unwrap_or(label))
        } else {
            (prefix, label)
        };
        let space = width.saturating_sub(prefix.width() + label.width() + 5);
        let mut line = Line::from(vec![
            prefix.fg(theme::QUIET),
            Span::styled(format!("[{}]", clip(&context, space)), style),
        ]);
        let gap = width.saturating_sub(line.width() + label.width() + 2);
        line.push_span(" ".repeat(gap));
        line.push_span(label.bold());
        frame.render_widget(Paragraph::new(line).bg(theme::NAV), area);
    }

    pub(super) fn shortcuts(&self, width: usize, standalone: bool) -> Line<'static> {
        if self.first_key {
            return theme::hints("gg First   Esc Cancel");
        }
        let current = self.rows.get(self.selected);
        let mut keys = Vec::new();
        if self.detail {
            keys.extend(["j/k Scroll", "h Back"]);
        } else if current.is_some() {
            keys.extend(["j/k Move", "l View"]);
        }
        if let Some(m) = current
            && let Some(reply) = &m.reply
            && !self.preview_only
        {
            if reply.state == "ready" {
                keys.push("i Edit");
                if !m.mail.to.is_empty() && reply.senders.contains(&m.mail.from) {
                    keys.push("s Review send");
                } else if reply.can_choose_from() {
                    keys.push("f Choose From");
                }
            }
            if matches!(reply.state.as_str(), "ready" | "sent") && !m.mail.to.is_empty() {
                keys.push("P Recipient notes");
            }
        }
        if !self.preview_only {
            keys.push("R Recipient files");
        }
        keys.extend(["r Refresh", "/ Search"]);
        let tail = if standalone
            && !self.detail
            && width >= keys[0].width() + "   ? More   Esc Close".width()
        {
            "   ? More   Esc Close"
        } else if width >= keys[0].width() + "   ? More".width() {
            "   ? More"
        } else {
            ""
        };
        render::shortcuts(width, keys[0], keys[1..].iter().copied(), tail)
    }

    fn pager(
        frame: &mut Frame,
        area: Rect,
        lines: Vec<Line<'static>>,
        scroll: u16,
    ) -> (u16, u16, bool) {
        let text = Paragraph::new(lines).wrap(Wrap { trim: false });
        let page = area.height.saturating_sub(1).max(1);
        let max = text
            .line_count(area.width)
            .saturating_sub(area.height.into());
        let scroll = scroll.min(max.min(u16::MAX as usize) as u16);
        frame.render_widget(text.scroll((scroll, 0)), area);
        (scroll, page, !area.is_empty() && usize::from(scroll) >= max)
    }

    pub(super) fn list(&mut self, frame: &mut Frame, main: Rect, mono: bool) {
        let (list, bar, area) = render::mail_panes(main, self.rows.len(), self.detail);
        let current = self.rows.get(self.selected);
        let width = usize::from(render::inset(list).width);
        if !list.is_empty() {
            let rows = self.rows.iter().enumerate().map(|(i, m)| row(i, m, width));
            render::draw_index(
                mono,
                frame,
                list,
                List::new(rows),
                current.map(|_| self.selected),
                true,
            );
        }
        let pos = self.selected + usize::from(current.is_some());
        let label = if self.detail { "Message" } else { "Outbox" };
        let loading =
            self.generation.is_none() && self.rows.is_empty() && self.unavailable.is_none();
        let mut status = if loading {
            Line::from("  Outbox")
        } else {
            Line::from(format!("  {label}  {pos}/{}", self.rows.len()))
        };
        if let Some(m) = current {
            let (name, color) = if render::has_status_pane(area) && !self.detail {
                (self.summary(), theme::INK)
            } else {
                let (name, color) = state(m);
                (name.to_owned(), color)
            };
            let gap = usize::from(bar.width).saturating_sub(name.width() + status.width() + 2);
            if gap > 0 {
                status.push_span(" ".repeat(gap));
                status.push_span(name.fg(color));
            }
        }
        frame.render_widget(Paragraph::new(status).style(render::bar(mono)), bar);
        if let Some(m) = current {
            let (rect, mut lines) = preview(frame, area, m);
            if self.detail {
                self.viewport = (rect, render::has_status_pane(area));
                self.motion.highlight(&mut lines);
            }
            (self.scroll, self.page, _) = Self::pager(frame, rect, lines, self.scroll);
        } else {
            let blank = self.unavailable.as_deref().unwrap_or(if loading {
                "Loading messages…"
            } else {
                "No outgoing messages in this context."
            });
            frame.render_widget(
                Paragraph::new(blank).wrap(Wrap { trim: false }),
                render::inset(area),
            );
        }
    }

    pub(super) fn content(
        &mut self,
        frame: &mut Frame,
        area: Rect,
        context: Option<&str>,
        mono: bool,
    ) {
        use Constraint::{Length, Min};
        let [title, main, info, footer] =
            Layout::vertical([Length(1), Min(0), Length(1), Length(1)]).areas(area);
        self.can_confirm = area.width >= 28 && area.height >= 10;
        self.title(frame, title, context, mono);
        frame.buffer_mut().set_style(footer, theme::strip());
        let (info, footer) = (render::inset(info), render::inset(footer));
        let color = if self.error {
            theme::ERROR
        } else {
            theme::QUIET
        };
        if let View::Search(input) = &self.view {
            input.render(frame, info);
        } else {
            frame.render_widget(Paragraph::new(clean(&self.notice)).fg(color), info);
        }
        let main = if context.is_some() && main.height >= 26 {
            render::below_bar(main)
        } else {
            main
        };
        let keys = match &mut self.view {
            View::Browse | View::Search(_) => {
                self.list(frame, main, mono);
                if matches!(self.view, View::Search(_)) && self.error {
                    Line::from(clean(&self.notice).fg(theme::ERROR))
                } else if matches!(self.view, View::Search(_)) {
                    let scope = if self.detail {
                        "Find in message"
                    } else {
                        "Find in Outbox"
                    };
                    theme::hints(&format!("{scope}   Enter Search   Esc Cancel"))
                } else {
                    self.shortcuts(footer.width.into(), true)
                }
            }
            View::Help => {
                (self.scroll, self.page, _) = Self::pager(
                    frame,
                    render::inset(main),
                    help::outbox(render::inset(main).width),
                    self.scroll,
                );
                theme::hints("j/k Scroll   Esc Back")
            }
            View::Contact(_) => {
                self.draw_contact(frame, render::inset(main), info, footer);
                return;
            }
            View::Directory(directory) => {
                let keys = directory.draw(frame, main, info, mono);
                if self.notice.is_empty() {
                    keys
                } else {
                    Line::from(clean(&self.notice).fg(theme::ERROR))
                }
            }
            View::Notes(review) => {
                let reader = render::reading_column(render::inset(main));
                let end;
                (self.scroll, self.page, end) =
                    Self::pager(frame, reader, review.lines(), self.scroll);
                review.reviewed |= self.can_confirm && end;
                if self.notice.is_empty() {
                    frame.render_widget(
                        Paragraph::new("For future drafts in this context").fg(theme::LABEL),
                        info,
                    );
                }
                theme::hints(review.keys())
            }
            View::Sender(i) => {
                let reply = self.rows[self.selected].reply.as_ref().unwrap();
                let options = List::new(reply.senders.iter().map(|s| clean(s)));
                render::draw_index(mono, frame, main, options, Some(*i), true);
                theme::hints("j/k Move   Enter Choose   Esc Cancel")
            }
            View::Confirm(edit) if matches!(edit.action.as_str(), "edit" | "cc") => {
                let m = &self.rows[self.selected];
                let reply = m.reply.as_ref().unwrap();
                let lines = edit.review_lines(m, reply, self.saved_draft.as_deref());
                (self.scroll, self.page, _) =
                    Self::pager(frame, render::reading_column(main), lines, self.scroll);
                theme::hints("Enter retry save   Esc abandon edits   j/k scroll")
            }
            View::Confirm(edit) => {
                let m = &self.rows[self.selected];
                let reply = m.reply.as_ref().unwrap();
                let reader = render::reading_column(main);
                // RecipientReview counts this exact envelope at this width.
                let lines = with_body(reply.envelope(m), m, reader, false);
                (self.scroll, self.page, _) = Self::pager(frame, reader, lines, self.scroll);
                let discard = edit.action == "discard";
                let color = if discard { theme::ERROR } else { theme::WHEN };
                if self.notice.is_empty() {
                    let summary = edit
                        .copy_summary()
                        .map(|v| format!("{v}   "))
                        .unwrap_or_default();
                    frame.render_widget(
                        Paragraph::new(format!("{summary}To  {}", clean(&m.mail.to))).fg(color),
                        info,
                    );
                }
                let hint = if discard {
                    "y discard draft   Esc cancel   j/k scroll"
                } else {
                    self.recipients
                        .send_keys(edit, m, reply, reader, self.scroll)
                };
                theme::hints(hint)
            }
        };
        frame.render_widget(Paragraph::new(keys), footer);
    }
}
