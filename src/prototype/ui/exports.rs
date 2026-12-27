//! Review one immutable snapshot at a time, outside the model's session.
use super::*;
use anyhow::Context;
use serde::Deserialize;
use std::cell::Cell;

#[derive(Deserialize)]
struct Item {
    id: Uuid,
    filename: String,
    size: usize,
    sha256: String,
    status: String,
    expires_at: i64,
    published_filename: Option<String>,
}

#[derive(Deserialize)]
struct Review {
    items: Vec<Item>,
    publisher: bool,
}

pub(super) struct Panel {
    context: String,
    review: Review,
    selected: usize,
    previous_scroll: u16,
    confirming: Option<bool>,
    visible: Cell<bool>,
}

impl Panel {
    fn current(&self) -> Option<&Item> {
        self.review.items.get(self.selected)
    }
    pub(super) fn lines(&self) -> Vec<Line<'static>> {
        let pending = self
            .review
            .items
            .iter()
            .filter(|item| item.status == "pending_review")
            .count();
        let mut lines = vec![
            Line::from(vec![
                "File exports   ".fg(theme::LABEL).bold(),
                clean(&self.context).fg(theme::INK),
                format!("   {pending} pending").fg(theme::WHEN),
            ]),
            Line::default(),
        ];
        let Some(item) = self.current() else {
            lines.push("No files awaiting review.".fg(theme::QUIET).into());
            return lines;
        };
        let state = match item.status.as_str() {
            "pending_review" => "Awaiting review",
            "publishing" => "Publishing · press r to refresh",
            "published" => "Published to the mirror · local saving unverified",
            "discarded" => "Discarded",
            "expired" => "Expired",
            "failed" => "Publication failed · check destination",
            _ => "Unknown outcome · check the mirror first",
        };
        lines.push(Line::from(vec![
            format!("{} / {}   ", self.selected + 1, self.review.items.len()).fg(theme::QUIET),
            clean(&item.filename).fg(theme::MARK).bold(),
        ]));
        lines.push(
            format!("{} bytes   ·   {state}", item.size)
                .fg(theme::KEY)
                .into(),
        );
        if let Some(name) = &item.published_filename {
            lines.push(format!("Published as   {}", clean(name)).into());
        }
        if item.status == "pending_review" {
            let when = chrono::DateTime::from_timestamp(item.expires_at, 0)
                .map(|t| t.format("%Y-%m-%d %H:%M UTC").to_string())
                .unwrap_or_default();
            lines.push(format!("Review by   {when}").fg(theme::WHEN).into());
        }
        lines.push(Line::default());
        lines.push("SHA-256".fg(theme::QUIET).into());
        lines.push(clean(&item.sha256).into());
        lines.push(Line::default());
        lines.push(format!("Mirror   {}/files/exports/", clean(&self.context)).into());
        lines.push(
            "All connected clients, including later reconnects."
                .fg(theme::WHEN)
                .into(),
        );
        if let Some(publish) = self.confirming {
            let text = if publish {
                "Publish this exact file to all clients?"
            } else {
                "Discard this captured file?"
            };
            lines.push(Line::default());
            lines.push(text.fg(theme::REQUEST).bold().into());
        } else if !self.review.publisher && item.status == "pending_review" {
            lines.push(
                "Publisher offline. Press r to refresh."
                    .fg(theme::ERROR)
                    .into(),
            );
        }
        lines
    }
    pub(super) fn draw(&self, frame: &mut Frame, area: Rect) {
        let detail = Paragraph::new(self.lines()).wrap(Wrap { trim: false });
        let visible = area.width > 0 && detail.line_count(area.width) <= usize::from(area.height);
        self.visible.set(self.confirming.is_some() && visible);
        if self.confirming.is_some() && !visible {
            frame.render_widget(
                Paragraph::new("Enlarge the window to review the full file details.")
                    .wrap(Wrap { trim: true })
                    .fg(theme::WHEN),
                area,
            );
        } else {
            frame.render_widget(detail, area);
        }
    }
    pub(super) fn hints(&self) -> &'static str {
        if self.confirming.is_some() {
            "y confirm   Esc cancel"
        } else if self.current().is_some_and(|r| r.status == "pending_review") {
            "j/k select   p publish   d discard   r refresh   Esc back"
        } else {
            "j/k select   r refresh   Esc back"
        }
    }
}

impl App {
    pub(super) fn has_exports(&self) -> bool {
        !self.policy().gdpr_strict
            && self.policy().has("Session")
            && self
                .state
                .status
                .live
                .as_ref()
                .and_then(|v| v["sandbox_exports"].as_array())
                .is_some_and(|contexts| contexts.iter().any(|name| name == self.context()))
    }

    pub(super) fn show_exports(&mut self, dir: &Path) -> Result<()> {
        let context = self.context().to_owned();
        let mut review: Review = serde_json::from_value(call(
            dir,
            Request::SandboxExports {
                context: context.clone(),
            },
        )?)?;
        review.items.sort_by_key(|r| r.status != "pending_review");
        let (previous_scroll, id) = match &self.preview {
            Some(Preview::Exports(p)) => (p.previous_scroll, p.current().map(|r| r.id)),
            _ => (self.scroll, None),
        };
        let selected = review
            .items
            .iter()
            .position(|r| Some(r.id) == id)
            .unwrap_or_default();
        self.input = None;
        self.scroll = 0;
        self.preview = Some(Preview::Exports(Panel {
            context,
            review,
            selected,
            previous_scroll,
            confirming: None,
            visible: Cell::new(false),
        }));
        Ok(())
    }

    pub(super) fn leave_exports(&mut self) {
        if let Some(Preview::Exports(panel)) = self.preview.take() {
            self.scroll = panel.previous_scroll;
        }
    }

    pub(super) fn export_key(&mut self, dir: &Path, key: KeyEvent) -> Result<()> {
        let context = self.context().to_owned();
        self.notice.clear();
        self.notice_error = false;
        let Some(Preview::Exports(panel)) = &mut self.preview else {
            return Ok(());
        };
        if panel.context != context {
            self.leave_exports();
            return Ok(());
        }
        let visible = panel.visible.replace(false);
        if let Some(publish) = panel.confirming.take() {
            // Confirmation is consumed by any key. Never carry it over a
            // selection change, terminal resize or context switch.
            if key.code == Key::Char('y')
                && key.modifiers.is_empty()
                && key.kind == KeyEventKind::Press
            {
                ensure!(visible, "Review the full file details before confirming");
                let item = panel.current().context("No file to review")?;
                let result = call(
                    dir,
                    Request::SandboxReview {
                        context,
                        id: item.id,
                        sha256: item.sha256.clone(),
                        publish,
                    },
                )?;
                let after: Item = serde_json::from_value(result)?;
                ensure!(
                    item.id == after.id && item.sha256 == after.sha256,
                    "Refresh the file list"
                );
                panel.review.items[panel.selected] = after;
            }
            return Ok(());
        }
        match key.code {
            Key::Esc | Key::Char('q' | 'h') => self.leave_exports(),
            Key::Char('j') | Key::Down => {
                panel.selected =
                    (panel.selected + 1).min(panel.review.items.len().saturating_sub(1))
            }
            Key::Char('k') | Key::Up => panel.selected = panel.selected.saturating_sub(1),
            Key::Char('r') => self.show_exports(dir)?,
            Key::Char('p' | 'd')
                if key.modifiers.is_empty()
                    && panel
                        .current()
                        .is_some_and(|item| item.status == "pending_review") =>
            {
                let publish = key.code == Key::Char('p');
                ensure!(
                    !publish || panel.review.publisher,
                    "Publisher unavailable. Press r to refresh."
                );
                panel.confirming = Some(publish);
            }
            _ => {}
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::super::display_tests::{reader, render_size};
    use super::*;

    #[test]
    fn exact_confirmation_visible_only_in_the_authorized_context() {
        let mut app = reader();
        let dir = Path::new("/no-server");
        assert!(!app.has_exports());
        app.state.status.live = Some(serde_json::json!({"sandbox_exports":[app.context()]}));
        assert!(app.completions().contains(&"exports"));
        let item = Item {
            id: Uuid::new_v4(),
            filename: "records.csv".to_owned(),
            size: 78,
            sha256: "a".repeat(64),
            status: "pending_review".into(),
            expires_at: 1800000000,
            published_filename: None,
        };
        app.preview = Some(Preview::Exports(Panel {
            context: app.context().into(),
            review: Review {
                items: vec![item],
                publisher: true,
            },
            selected: 0,
            previous_scroll: 8,
            confirming: None,
            visible: Cell::new(false),
        }));
        app.key(dir, Key::Char('p').into()).unwrap();
        render_size(&app, 38, 10);
        assert!(
            app.key(dir, Key::Char('y').into())
                .unwrap_err()
                .to_string()
                .contains("full file")
        );
        app.key(dir, Key::Char('p').into()).unwrap();
        let wide = render_size(&app, 100, 24);
        let text = wide
            .content()
            .iter()
            .map(|c| c.symbol())
            .collect::<String>();
        assert!(
            text.contains("Publish this exact file")
                && text.contains("records.csv")
                && text.contains("All connected clients")
        );
        app.key(dir, Key::Esc.into()).unwrap();
        app.key(dir, Key::Char('y').into()).unwrap();
        app.key(dir, Key::Esc.into()).unwrap();
        assert!(app.preview.is_none() && app.scroll == 8);
    }
}
