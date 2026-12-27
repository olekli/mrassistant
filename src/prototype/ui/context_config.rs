//! Settings use an explicit read and revision-checked save on the reader socket.
use super::*;
use crate::prototype::settings_schema::{self, MAX_BYTES, MAX_CONTEXTS};
use anyhow::Context;
use toml_edit::{DocumentMut, Item, Table};

mod yaml;

#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) enum ConfigFile {
    Mail,
    Slack,
    Calendars,
    Navigation,
    Description(String),
}

const LOCAL: &str = "<<<<<<< Your unsaved settings";
const CURRENT: &str = "======= Current saved settings";
const END: &str = ">>>>>>> Keep the settings you want and remove all three markers";

fn unresolved(text: &str) -> bool {
    text.lines()
        .any(|line| matches!(line.trim(), LOCAL | CURRENT | END))
}

fn compare_versions(local: &str, current: &str) -> String {
    let mut comparison = String::new();
    for (marker, text) in [(LOCAL, local), (CURRENT, current)] {
        comparison.push_str(marker);
        comparison.push('\n');
        comparison.push_str(text);
        if !text.ends_with('\n') {
            comparison.push('\n');
        }
    }
    comparison.push_str(END);
    comparison.push('\n');
    comparison
}

fn document(text: &str) -> Result<DocumentMut> {
    text.parse()
        .map_err(|_: toml_edit::TomlError| anyhow::anyhow!("Cannot read stored settings"))
}

fn contexts(doc: &DocumentMut) -> Result<&dyn toml_edit::TableLike> {
    doc.get("contexts")
        .and_then(Item::as_table_like)
        .context("Missing contexts")
}

fn check_name(name: &str) -> Result<()> {
    ensure!(
        settings_schema::valid_id(name),
        "Start with a lowercase letter and use up to 32 lowercase letters, digits, - or _"
    );
    ensure!(name != "briefing", "The name briefing is reserved");
    Ok(())
}

impl ConfigFile {
    fn open(&self, app: &App, doc: &DocumentMut) -> Result<(String, String)> {
        let name = match self {
            Self::Mail => "mail.yaml",
            Self::Slack => "slack.yaml",
            Self::Calendars => "calendars.yaml",
            Self::Navigation => unreachable!("Navigation is local"),
            Self::Description(name) => {
                check_name(name)?;
                let desc = contexts(doc)?
                    .get(name)
                    .and_then(|item| item.get("description"))
                    .and_then(Item::as_str)
                    .context("Missing context description")?;
                let mut text = desc.to_owned();
                if !text.ends_with('\n') {
                    text.push('\n');
                }
                return Ok((format!("{name}.md"), text));
            }
        };
        Ok((name.into(), yaml::render(self, app, doc)?))
    }

    fn merge(&self, mut doc: DocumentMut, text: &str) -> Result<String> {
        if let Self::Description(name) = self {
            let desc = text.strip_suffix('\n').unwrap_or(text);
            ensure!(
                settings_schema::valid_description(desc),
                "Use a description of 1–8000 characters"
            );
            ensure!(contexts(&doc)?.contains_key(name), "Unknown context");
            doc["contexts"][name]["description"] = toml_edit::value(desc);
        } else {
            yaml::merge(self, &mut doc, text)?;
        }
        Ok(doc.to_string())
    }
}

impl App {
    pub(super) fn can_configure(&self) -> bool {
        (self.state.slack_preview
            && self.state.status.live.is_none()
            && !self.workspace
            && !self.state.context_config.is_empty())
            || self
                .state
                .status
                .live
                .as_ref()
                .is_some_and(|live| live["settings"] == true)
    }

    pub(super) fn load_settings(&mut self, dir: &Path) -> Result<()> {
        ensure!(self.can_configure(), "Settings unavailable");
        if self.state.status.live.is_some() {
            let settings = call(dir, Request::GetSettings)?;
            let revision = settings["revision"]
                .as_i64()
                .context("Missing settings revision")?;
            let config = settings["config"]
                .as_str()
                .context("Missing context settings")?
                .to_owned();
            self.check_settings_order(&config)?;
            let channels = if settings["channels"].is_null() {
                Default::default()
            } else {
                serde_json::from_value(settings["channels"].clone())?
            };
            let accounts = settings
                .get("senders")
                .map(|v| serde_json::from_value(v.clone()))
                .transpose()?
                .unwrap_or_default();
            self.settings_revision = revision;
            self.state.context_config = config;
            self.channel_labels = channels;
            self.state.slack_choices = self.channel_labels.keys().cloned().collect();
            self.sending_accounts = accounts;
            return Ok(());
        }
        self.check_settings_order(&self.state.context_config)
    }

    fn check_settings_order(&self, config: &str) -> Result<()> {
        let doc = document(config)?;
        ensure!(
            contexts(&doc)?
                .iter()
                .map(|(name, _)| name)
                .eq(self.server_order.iter().map(String::as_str)),
            "Contexts changed · reopen the workspace"
        );
        Ok(())
    }

    pub(super) fn add_context(&mut self, dir: &Path, name: &str, confirmed: bool) -> Result<()> {
        check_name(name)?;
        let mut doc = document(&self.state.context_config)?;
        let current = contexts(&doc)?;
        ensure!(!current.contains_key(name), "That context already exists");
        ensure!(
            current.len() < MAX_CONTEXTS,
            "Keep at most {MAX_CONTEXTS} contexts"
        );
        if self.workspace && !self.dynamic_layout() && !confirmed {
            self.confirm_context(name);
            return Ok(());
        }
        // Descriptions are required by the classifier. Use the name until
        // the user opens this context to write a more specific description.
        let mut table = Table::new();
        table.insert("description", toml_edit::value(name));
        doc["contexts"]
            .as_table_like_mut()
            .context("Missing contexts")?
            .insert(name, Item::Table(table));
        self.save_settings(dir, &doc.to_string())?;
        self.notice = format!(
            "Settings updated · Added {name} · Choose it in Contexts to edit its description"
        );
        Ok(())
    }

    pub(super) fn edit_settings(
        &mut self,
        dir: &Path,
        file: ConfigFile,
        retry: Option<String>,
    ) -> Result<()> {
        if file == ConfigFile::Navigation {
            return self.edit_navigation(dir, retry);
        }
        ensure!(self.can_configure(), "Settings unavailable");
        // A previous save may have succeeded despite a lost response. Read
        // before retrying and keep the original input until the read succeeds.
        let revision = self.settings_revision;
        if retry.is_some() && self.state.status.live.is_some() {
            self.load_settings(dir)?;
        }
        let doc = document(&self.state.context_config)?;
        let (filename, initial) = file.open(self, &doc)?;
        self.input = None;
        let edited = match retry {
            Some(local) if local == initial => {
                self.notice = "Settings already match the saved version".into();
                return Ok(());
            }
            Some(local) if revision != self.settings_revision => {
                Some(compare_versions(&local, &initial))
            }
            other => other,
        };
        self.redraw = true;
        let text = match draft::edit_text(
            dir,
            &filename,
            edited.as_deref().unwrap_or(&initial),
            (2 * MAX_BYTES + 512) as u64,
        ) {
            Ok(text) => text,
            Err(error) => {
                if let Some(text) = edited {
                    self.retry_settings(file, text, error);
                    return Ok(());
                }
                return Err(error);
            }
        };
        if text == initial {
            self.notice = "Settings unchanged".into();
            return Ok(());
        }
        if unresolved(&text) || text.len() > MAX_BYTES {
            self.retry_settings(
                file,
                text,
                anyhow::anyhow!("Resolve the comparison and keep one settings file under 2 MiB"),
            );
            return Ok(());
        }
        let saved = file.merge(doc, &text).and_then(|config| {
            if config == self.state.context_config {
                return Ok("Settings unchanged");
            }
            self.save_settings(dir, &config)?;
            Ok("Settings updated")
        });
        match saved {
            Ok(notice) => self.notice = notice.into(),
            Err(error) => self.retry_settings(file, text, error),
        }
        Ok(())
    }

    pub(super) fn apply_preferences(&mut self, prefs: Preferences) {
        let current = self.context().to_owned();
        self.state.policies.sort_by_key(|p| {
            (
                prefs.rank(&p.name),
                self.server_order.iter().position(|name| name == &p.name),
            )
        });
        self.context_index = self
            .state
            .policies
            .iter()
            .position(|p| p.name == current)
            .unwrap_or_default();
        self.origins.clear();
        self.preferences = prefs;
    }

    fn edit_navigation(&mut self, dir: &Path, retry: Option<String>) -> Result<()> {
        self.input = None;
        let initial = Preferences::load()?.render(&self.server_order)?;
        self.redraw = true;
        let text = draft::edit_text(
            dir,
            "navigation.yaml",
            retry.as_deref().unwrap_or(&initial),
            MAX_BYTES as u64,
        )?;
        if text == initial {
            self.notice = "Settings unchanged".into();
            return Ok(());
        }
        let saved = Preferences::parse(&text, &self.server_order).and_then(|prefs| {
            prefs.save()?;
            Ok(prefs)
        });
        match saved {
            Ok(prefs) if self.workspace => {
                // Pane IDs, strict provider assignments and tmux key tables
                // are pinned for the lifetime of a workspace. Leave drafts intact.
                self.preferences.confirm_ignore_similar = prefs.confirm_ignore_similar;
                self.notice = "Navigation saved · Reopen for order or shortcut changes".into();
            }
            Ok(prefs) => {
                self.apply_preferences(prefs);
                self.notice = "Navigation saved".into();
            }
            Err(error) => self.retry_settings(ConfigFile::Navigation, text, error),
        }
        Ok(())
    }

    fn save_settings(&mut self, dir: &Path, config: &str) -> Result<()> {
        ensure!(self.can_configure(), "Settings unavailable");
        let proposed = document(config)?;
        // Even if an edit changes the way a table is serialized, it cannot
        // rename, remove or reorder a context via the legacy save protocol.
        ensure!(
            contexts(&proposed)?
                .iter()
                .take(self.state.policies.len())
                .map(|(name, _)| name)
                .eq(self.server_order.iter().map(String::as_str)),
            "Keep the existing contexts and their order"
        );
        if self.state.status.live.is_some() {
            ensure!(
                !self.triage_dirty()
                    || (self.dynamic_layout()
                        && contexts(&proposed)?.len() > self.state.policies.len()),
                "Apply or clear staged choices before changing live sources"
            );
            let reply = call(
                dir,
                Request::SaveSettings {
                    revision: self.settings_revision,
                    config: config.into(),
                },
            )?;
            self.input = None;
            if self.workspace && !self.dynamic_layout() && reply["catalog_changed"] == true {
                self.reopen_workspace = true;
                return Ok(());
            }
            let next = snapshot(dir)?;
            ensure!(
                next.status.live.is_some() && !next.policies.is_empty(),
                "Reopen the workspace to load saved settings"
            );
            return self.settings_snapshot(dir, next);
        }
        let request = Request::PreviewContexts {
            generation: self
                .state
                .page
                .as_ref()
                .context("Missing settings revision")?
                .generation,
            config: config.into(),
            staged: self.staged_messages(&proposed)?,
        };
        let next: Snapshot = serde_json::from_value(call(dir, request)?)?;
        ensure!(
            next.slack_preview && next.status.live.is_none() && !next.policies.is_empty(),
            "Invalid preview response"
        );

        self.settings_snapshot(dir, next)
    }

    fn settings_snapshot(&mut self, dir: &Path, mut next: Snapshot) -> Result<()> {
        // The success response includes the new ordering and rerouted rows.
        // Old navigation indices and filters may refer to archived contexts.
        self.server_order = next.policies.iter().map(|p| p.name.clone()).collect();
        next.policies
            .sort_by_key(|p| self.preferences.rank(&p.name));
        self.sync_layout(&mut next)?;
        Self::add_outbox_view(&mut next);
        let index = next.policies.iter().position(|p| p.name == self.context());
        self.reconcile_choices(&next);
        self.state = next;
        self.context_index = index.unwrap_or(0);
        self.input = None;
        self.origins.clear();
        self.search = Search::default();
        self.overview = Default::default();
        self.scroll = 0;
        self.body_id.clear();
        self.body.clear();
        self.live_bodies.clear();
        if index.is_none() || !self.policy().has(self.mode.label()) {
            self.reset_view(self.default_view());
        } else if self.mode == Mode::Triage
            && !self
                .message()
                .is_some_and(|m| m.needs_triage(self.context()))
        {
            self.selected.clear();
        }
        self.motion.clear_detail();
        self.select(dir, 0);
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn compare_unsaved_settings_with_the_changed_section_only() {
        let comparison = compare_versions("local", "current\n");
        assert_eq!(
            comparison,
            format!("{LOCAL}\nlocal\n{CURRENT}\ncurrent\n{END}\n")
        );
        for marker in [LOCAL, CURRENT, END] {
            assert!(unresolved(&format!("description\n  {marker}\n")));
        }
        assert!(!unresolved("Personal messages\n========\n"));
    }

    const SAVED: &str = r#"# Existing settings
[contexts.work]
description = "Lectures"
mail = ["office"]
slack = ["C789"]
default_sender = "Alex@example.test"
[contexts.home]
description = "Home"
calendars = ["team"]
[mail.office]
address = "Alex@example.test"
imap_port = 993
imap_host = "smtp.example.test"
credential_ref = "mail-office"
always_bcc = "archive@example.test"
[calendar.team]
username = "01234"
collection_url = "https://calendar.example.test/alex/team/"
credential_ref = "team-calendar"
"#;

    #[test]
    fn yaml_round_trips_without_rewriting_unrelated_settings() {
        let mut app = display_tests::reader();
        app.state.slack_choices = vec!["C789".into()];
        app.channel_labels.insert(
            "C789".into(),
            "#garden\ncontexts: {}\u{2028}extra: 1".into(),
        );
        for file in [ConfigFile::Mail, ConfigFile::Slack, ConfigFile::Calendars] {
            let doc = document(SAVED).unwrap();
            let (_, text) = file.open(&app, &doc).unwrap();
            assert!(text.contains("# Example"));
            assert!(!text.contains("Lectures"));
            assert_eq!(
                text.contains("archive@example.test"),
                file == ConfigFile::Mail
            );
            assert_eq!(
                text.contains("team-calendar"),
                file == ConfigFile::Calendars
            );
            assert_eq!(text.contains("#garden"), file == ConfigFile::Slack);
            assert_eq!(file.merge(doc, &text).unwrap(), SAVED);
        }
        let edited = ConfigFile::Slack
            .merge(
                document(SAVED).unwrap(),
                "contexts: {home: ['@mira'], work: ['#garden']}",
            )
            .unwrap();
        let doc = document(&edited).unwrap();
        assert_eq!(doc["contexts"]["home"]["slack"][0].as_str(), Some("@mira"));
        assert_eq!(
            doc["contexts"]["work"]["slack"][0].as_str(),
            Some("#garden")
        );
        for file in [ConfigFile::Mail, ConfigFile::Calendars] {
            assert_eq!(
                file.open(&app, &doc).unwrap(),
                file.open(&app, &document(SAVED).unwrap()).unwrap()
            );
        }
        assert!(
            contexts(&doc)
                .unwrap()
                .iter()
                .map(|(name, _)| name)
                .eq(["work", "home"])
        );
    }

    #[test]
    fn mail_yaml_configures_email_me_on_the_primary_address() {
        let app = display_tests::reader();
        let file = ConfigFile::Mail;
        let text = r#"accounts:
  primary:
    address: me@example.test
    email_me_authserv_id: mx.example.test
contexts: {work: [], home: []}
default_senders: {}
"#;
        let saved = file.merge(document(SAVED).unwrap(), text).unwrap();
        let doc = document(&saved).unwrap();
        assert_eq!(
            doc["mail"]["primary"]["email_me_authserv_id"].as_str(),
            Some("mx.example.test")
        );
        let (_, rendered) = file.open(&app, &doc).unwrap();
        assert!(rendered.contains("\n    email_me_authserv_id: mx.example.test"));
        assert_eq!(file.merge(doc, &rendered).unwrap(), saved);
        assert!(
            file.merge(
                document(SAVED).unwrap(),
                &text.replace("mx.example.test", "true")
            )
            .is_err()
        );
    }

    #[test]
    fn invalid_or_incomplete_yaml_cannot_drop_contexts_or_change_other_sections() {
        for text in [
            "",
            "contexts: {work: []}",
            "contexts: {work: [], other: []}",
            "contexts: {work: [], home: [], work: []}",
            "contexts: {work: [], home: [null]}",
            "contexts: {work: [], home: []}\naccounts: {}",
            "contexts: {work: [], home: []}\n---\ncontexts: {}",
            "contexts: [sensitive",
        ] {
            let error = ConfigFile::Slack
                .merge(document(SAVED).unwrap(), text)
                .unwrap_err();
            assert!(!error.to_string().contains("sensitive"));
        }
        for text in [
            "accounts: {}\ncontexts: {home: [], work: []}",
            "accounts: {}\ncontexts: {home: [], work: []}\ndefault_senders: {oops: a@b.test}",
            "accounts: {a: {password: sensitive}}\ncontexts: {home: [], work: []}\ndefault_senders: {}",
            "accounts: {a: {address: a@b.test, address: c@b.test}}\ncontexts: {home: [], work: []}\ndefault_senders: {}",
        ] {
            let error = ConfigFile::Mail
                .merge(document(SAVED).unwrap(), text)
                .unwrap_err();
            assert!(!error.to_string().contains("sensitive"));
        }
    }

    #[test]
    fn descriptions_are_plain_text_and_context_names_are_safe_filenames() {
        let app = display_tests::reader();
        for name in [
            "",
            "briefing",
            ".",
            "../work",
            "new/other",
            "1work",
            "UPPER",
            &"a".repeat(33),
        ] {
            assert!(check_name(name).is_err());
        }
        let file = ConfigFile::Description("work".into());
        assert_eq!(
            file.open(&app, &document(SAVED).unwrap()).unwrap(),
            ("work.md".into(), "Lectures\n".into())
        );
        let body = "Überblick\n[contexts.forged]\ndescription = 'inert'\n";
        let edited = file.merge(document(SAVED).unwrap(), body).unwrap();
        let doc = document(&edited).unwrap();
        assert_eq!(contexts(&doc).unwrap().len(), 2);
        assert_eq!(file.open(&app, &doc).unwrap().1, body);
        for text in ["  \n", "bad\0text", &"a".repeat(8001)] {
            assert!(file.merge(doc.clone(), text).is_err());
        }
    }

    #[test]
    fn adding_a_context_in_a_workspace_requires_confirmation_and_can_be_cancelled() {
        let mut app = display_tests::reader();
        app.state.status.live = Some(serde_json::json!({"settings":true}));
        app.state.context_config = SAVED.into();
        app.workspace = true;
        let dir = Path::new("/unused");
        app.add_context(dir, "events", false).unwrap();
        assert!(
            app.input
                .as_ref()
                .unwrap()
                .hint(&app)
                .contains("reopens the workspace")
        );
        app.edit_key(dir, KeyEvent::new(Key::Esc, KeyModifiers::NONE))
            .unwrap();
        assert!(app.input.is_none());
        assert!(!app.reopen_workspace);
        assert_eq!(app.state.context_config, SAVED);
    }
}
