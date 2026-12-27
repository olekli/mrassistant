//! Interactive, native login. The reader launches this as a separate process.
//! The callback, tokens and keychain stay out of the reader and its helpers.
use super::{Client, ExitCode, Profile, Store, oauth, origin, save_login};
use anyhow::{Context, Result, ensure};
use crossterm::event::{
    self, DisableBracketedPaste, EnableBracketedPaste, Event, KeyCode as Key, KeyEvent,
    KeyEventKind, KeyModifiers as Mod,
};
use ratatui::{
    DefaultTerminal,
    layout::{Constraint, Layout},
    style::{Color, Stylize},
    text::Line,
    widgets::{Paragraph, Wrap},
};
use std::io::{self, IsTerminal};
use std::time::Duration;

#[derive(Debug)]
struct Cancelled;

impl std::fmt::Display for Cancelled {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Login cancelled")
    }
}

impl std::error::Error for Cancelled {}

fn input() -> Result<Event> {
    let event = event::read()?;
    if let Event::Key(key) = event
        && key.kind == KeyEventKind::Press
        && (key.code == Key::Esc
            || key.code == Key::Char('c') && key.modifiers.contains(Mod::CONTROL))
    {
        return Err(Cancelled.into());
    }
    Ok(event)
}

pub(super) async fn wait<T>(operation: impl Future<Output = T>) -> Result<T> {
    tokio::pin!(operation);
    loop {
        tokio::select! {
            result = &mut operation => return Ok(result),
            _ = tokio::time::sleep(Duration::from_millis(80)) => {
                // With crossterm's use-dev-tty backend a zero timeout skips
                // polling the terminal entirely, including buffered Esc.
                if event::poll(Duration::from_millis(2))? {
                    input()?;
                }
            }
        }
    }
}

struct Restore;

impl Drop for Restore {
    fn drop(&mut self) {
        let _ = crossterm::execute!(io::stdout(), DisableBracketedPaste);
        ratatui::restore();
    }
}

struct Screen<'a> {
    profile: &'a str,
    site: String,
    issuer: Option<String>,
    error: Option<String>,
}

fn gateway(value: &str) -> Result<String> {
    let value = value.trim();
    if value.contains("://") || value.is_empty() {
        origin(value)
    } else {
        origin(&format!("https://{value}"))
    }
}

impl Screen<'_> {
    fn show(&self, terminal: &mut DefaultTerminal, busy: Option<&str>) -> Result<bool> {
        let mut fits = false;
        terminal.draw(|frame| {
            let [header, body, footer] = Layout::vertical([
                Constraint::Length(1),
                Constraint::Min(0),
                Constraint::Length(1),
            ])
            .areas(frame.area());
            let plain = crossterm::style::Colored::ansi_color_disabled();
            let color = |index| {
                if plain {
                    Color::Reset
                } else {
                    Color::Indexed(index)
                }
            };
            let bar = |text: String| Paragraph::new(text).bg(color(234)).fg(color(117)).bold();
            frame.render_widget(
                bar(format!(
                    "  mrassistant   │   Sign in   ·   {}",
                    self.profile
                )),
                header,
            );
            let mut lines = vec![
                Line::default(),
                "  Gateway".fg(color(183)).bold().into(),
                Line::from(vec![
                    format!("  {}", self.site).into(),
                    if self.issuer.is_none() && busy.is_none() {
                        "▏".fg(color(117))
                    } else {
                        "".into()
                    },
                ]),
            ];
            if let Some(issuer) = &self.issuer {
                lines.extend([
                    Line::default(),
                    "  Login service".fg(color(183)).bold().into(),
                    format!("  {issuer}").into(),
                ]);
            }
            lines.push(Line::default());
            let note = if let Some(message) = busy {
                message
            } else if self.issuer.is_some() {
                "Check both addresses. Continue in your browser on this computer."
            } else {
                "Enter the HTTPS address of your mrassistant gateway."
            };
            lines.push(format!("  {note}").fg(color(248)).into());
            if let Some(error) = &self.error {
                lines.push(Line::default());
                lines.push(format!("  {error}").fg(color(210)).into());
            }
            let content = Paragraph::new(lines)
                .fg(color(252))
                .bg(color(16))
                .wrap(Wrap { trim: false });
            // Never approve a pair of endpoints which does not fit on screen.
            fits = body.width >= 24 && content.line_count(body.width) <= body.height as usize;
            frame.render_widget(content, body);
            let hints = if busy.is_some() {
                "  Esc Cancel"
            } else if !fits {
                "  Enlarge the window   Esc Cancel"
            } else if self.issuer.is_some() {
                "  Enter Open browser   Esc Cancel"
            } else {
                "  Enter Continue   Ctrl-U Clear   Esc Cancel"
            };
            frame.render_widget(bar(hints.to_owned()), footer);
        })?;
        Ok(fits)
    }

    fn confirm(&mut self, terminal: &mut DefaultTerminal) -> Result<()> {
        loop {
            let fits = self.show(terminal, None)?;
            let event = input()?;
            if fits
                && let Event::Key(KeyEvent {
                    code: Key::Enter,
                    kind: KeyEventKind::Press,
                    ..
                }) = event
            {
                return Ok(());
            }
            if self.issuer.is_some() {
                continue;
            }
            self.error = None;
            match event {
                Event::Paste(value) => {
                    if let Ok(url) = gateway(&value) {
                        self.site = url;
                    } else {
                        self.site.clear();
                        self.error =
                            Some("Paste an HTTPS origin without a path or credentials.".into());
                    }
                }
                Event::Key(key) if key.kind != KeyEventKind::Release => match key.code {
                    Key::Char('u') if key.modifiers.contains(Mod::CONTROL) => self.site.clear(),
                    Key::Backspace | Key::Char('h')
                        if key.code == Key::Backspace || key.modifiers.contains(Mod::CONTROL) =>
                    {
                        self.site.pop();
                    }
                    // Validate the entire address on Enter. Silently dropping
                    // punctuation such as @ or ? could select a different host.
                    Key::Char(c)
                        if self.site.len() <= 512
                            && !key
                                .modifiers
                                .intersects(Mod::ALT | Mod::CONTROL | Mod::SUPER)
                            && !c.is_control() =>
                    {
                        self.site.push(c)
                    }
                    _ => {}
                },
                _ => {}
            }
        }
    }
}

async fn interact(client: &Client, store: &Store, old: Option<&Profile>) -> Result<()> {
    let mut terminal = ratatui::try_init()?;
    let _restore = Restore;
    crossterm::execute!(io::stdout(), EnableBracketedPaste)?;
    let mut screen = Screen {
        profile: &store.name,
        site: old.map_or_else(String::new, |p| p.origin.clone()),
        issuer: old.map(|p| p.meta.issuer.clone()),
        error: None,
    };
    loop {
        screen.confirm(&mut terminal)?;
        screen.error = None;
        let result = async {
            let site = gateway(&screen.site)?;
            screen.site.clone_from(&site);
            screen.show(&mut terminal, Some("Checking gateway…"))?;
            let (meta, endpoints) = wait(oauth::discover(client, &site)).await??;
            if let Some(previous) = old {
                ensure!(
                    previous.meta == meta && previous.endpoints == endpoints,
                    "The login service changed. Check the installation before signing in."
                );
            } else {
                screen.issuer = Some(meta.issuer.clone());
                screen.confirm(&mut terminal)?;
            }
            screen.show(
                &mut terminal,
                Some("Complete sign-in in your browser on this computer…"),
            )?;
            let (next, _, refresh) =
                oauth::sign_in(client, &site, oauth::Browser::Prompt, meta, endpoints).await?;
            save_login(client, store, old, false, next, refresh).await
        }
        .await;
        match result {
            Ok(()) => return Ok(()),
            Err(error) if error.is::<Cancelled>() => return Err(error),
            Err(error) => {
                screen.issuer = old.map(|p| p.meta.issuer.clone());
                screen.error = Some(error.to_string());
            }
        }
    }
}

pub(super) async fn run(client: &Client, store: &Store, binding: Option<&str>) -> Result<ExitCode> {
    ensure!(
        io::stdin().is_terminal() && io::stdout().is_terminal(),
        "Login requires a terminal"
    );
    let old = store.read()?;
    if let Some(root) = binding {
        let profile = old.as_ref().context("The original profile is missing")?;
        ensure!(
            profile.root() == root,
            "The active profile changed. Reopen the app."
        );
    }
    match interact(client, store, old.as_ref()).await {
        Ok(()) => Ok(ExitCode::SUCCESS),
        Err(error) if error.is::<Cancelled>() => Ok(ExitCode::from(130)),
        Err(error) => Err(error),
    }
}
