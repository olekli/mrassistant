//! Each editor sees one part of the shared settings. Keep the revision and the
//! original document pinned until save so edits cannot alter other sections.
use super::*;
use toml_edit::Array;
use yaml_serde::{Mapping, Value};

const MAIL: &str = "\
# Mail Accounts · Use credential references only. Never enter passwords or tokens.
# Example
# accounts:
#   office:
#     address: alex@example.test
#     imap_host: imap.example.test
#     imap_port: 993
#     credential_ref: mail-office
#   primary:
#     address: me@example.test
#     always_bcc: archive@example.test
#     email_me_authserv_id: mx.example.test
# contexts:
#   work: [office]
# default_senders:
#   work: me@example.test
#
# Only list inboxes under contexts. Address-only entries use existing senders.
# Remove always_bcc to disable it. Exact reply matches take priority over defaults.
# Use default_senders: {} to clear defaults.
# Email Me is optional on address-only entries for your primary mailbox.
# Set email_me_authserv_id to your provider's authentication server ID only
# if it adds its own Authentication-Results above the first Received header.
# New authenticated [emailme] messages sent directly from info@emailmeapp.net
# to this address will create a task and be marked read. Remove the field to disable.
# Available From addresses for defaults, Always BCC and Email Me
";

const CALENDARS: &str = "\
# Calendars · Additional CalDAV collections. Never enter passwords or tokens.
# Example
# calendars:
#   team:
#     username: alex
#     collection_url: https://calendar.example.test/alex/team/
#     credential_ref: calendar-team
# contexts:
#   work: [team]
";

const SLACK: &str = "\
# Slack Channels · Follow channels and DMs by ID. Never enter a token.
# Example
# contexts:
#   work: [C789, D012]
";

impl ConfigFile {
    fn source_field(&self) -> &'static str {
        match self {
            Self::Mail => "mail",
            Self::Slack => "slack",
            Self::Calendars => "calendars",
            Self::Description(_) | Self::Navigation => unreachable!(),
        }
    }

    // (editor key, storage key)
    fn accounts(&self) -> Option<(&'static str, &'static str)> {
        match self {
            Self::Mail => Some(("accounts", "mail")),
            Self::Calendars => Some(("calendars", "calendar")),
            _ => None,
        }
    }
}

fn comment(text: &mut String, s: &str) {
    // Slack display names are untrusted. Keep even YAML line breaks in the comment.
    text.push_str("#   ");
    text.push_str(&clean(s).replace(['\u{2028}', '\u{2029}'], " "));
    text.push('\n');
}

pub(super) fn render(file: &ConfigFile, app: &App, doc: &DocumentMut) -> Result<String> {
    let mut text = match file {
        ConfigFile::Mail => MAIL,
        ConfigFile::Calendars => CALENDARS,
        ConfigFile::Slack => SLACK,
        ConfigFile::Description(_) | ConfigFile::Navigation => unreachable!(),
    }
    .to_owned();
    if *file == ConfigFile::Mail {
        if app.state.slack_preview {
            comment(
                &mut text,
                "Synthetic addresses only. The preview sends no mail.",
            );
        } else if app.sending_accounts.is_empty() {
            comment(&mut text, "No connected senders");
        }
        for address in &app.sending_accounts {
            comment(&mut text, address);
        }
    }
    if *file == ConfigFile::Slack && app.state.slack_preview {
        text.push_str("# In this preview, use quoted names such as ['#garden', '@mira'].\n");
    }
    text.push_str("\n# Keep every context below. Use [] for no subscriptions.\n");
    text.push_str(&yaml_serde::to_string(&projection(file, doc)?)?);
    if *file == ConfigFile::Slack {
        // Put long directories after the settings so subscriptions are easy to find.
        if app.state.slack_choices.is_empty() {
            text.push_str(
                "\n# No conversations discovered yet. Check Slack setup on the server.\n",
            );
        } else {
            text.push_str("\n# Available channels and DMs\n");
        }
        for id in &app.state.slack_choices {
            if let Some(label) = app.channel_labels.get(id) {
                comment(&mut text, &format!("{id}  {label}"));
            } else {
                comment(&mut text, id);
            }
        }
    }
    Ok(text)
}

fn projection(file: &ConfigFile, doc: &DocumentMut) -> Result<Mapping> {
    let mut settings = Mapping::new();
    if let Some((key, group)) = file.accounts() {
        let mut accounts = Mapping::new();
        if let Some(table) = doc.get(group).and_then(Item::as_table_like) {
            for (id, account) in table.iter() {
                let mut fields = Mapping::new();
                for (field, item) in account.as_table_like().context("Expected account")?.iter() {
                    let value = match item.as_integer() {
                        Some(n) => Value::from(n),
                        None => Value::from(item.as_str().context("Expected account field")?),
                    };
                    fields.insert(field.into(), value);
                }
                accounts.insert(id.into(), Value::Mapping(fields));
            }
        }
        settings.insert(key.into(), Value::Mapping(accounts));
    }
    let mut sources = Mapping::new();
    let mut senders = Mapping::new();
    for (name, context) in contexts(doc)?.iter() {
        let mut list = Vec::new();
        if let Some(ids) = context.get(file.source_field()) {
            for id in ids.as_array().context("Expected subscriptions")? {
                list.push(Value::from(id.as_str().context("Expected source ID")?));
            }
        }
        sources.insert(name.into(), Value::Sequence(list));
        if let Some(sender) = context.get("default_sender").and_then(Item::as_str) {
            senders.insert(name.into(), sender.into());
        }
    }
    settings.insert("contexts".into(), Value::Mapping(sources));
    if *file == ConfigFile::Mail {
        settings.insert("default_senders".into(), Value::Mapping(senders));
    }
    Ok(settings)
}

fn account_table(group: &str, accounts: &Mapping) -> Result<Item> {
    let mut table = Table::new();
    table.set_implicit(true);
    for (id, account) in accounts {
        let id = id.as_str().context("Use a text account ID")?;
        ensure!(settings_schema::valid_id(id), "Invalid account ID");
        let mut fields = Table::new();
        for (field, value) in account
            .as_mapping()
            .context("Use a mapping for each account")?
        {
            let field = field.as_str().context("Use a field name")?;
            settings_schema::check_field(group, field)?;
            let item = if field.ends_with("_port") {
                toml_edit::value(value.as_i64().context("Use a number for the port")?)
            } else {
                toml_edit::value(
                    value
                        .as_str()
                        .with_context(|| format!("Use text for {field}"))?,
                )
            };
            fields.insert(field, item);
        }
        ensure!(!fields.is_empty(), "Empty account {id}");
        table.insert(id, Item::Table(fields));
    }
    Ok(Item::Table(table))
}

pub(super) fn merge(file: &ConfigFile, doc: &mut DocumentMut, text: &str) -> Result<()> {
    // The parser diagnostic can include a pasted secret. Report only its location.
    let edited: Mapping = yaml_serde::from_str(text).map_err(|error| {
        let line = error.location().map_or(1, |loc| loc.line());
        anyhow::anyhow!("Invalid YAML on line {line}")
    })?;
    let original = projection(file, doc)?;
    ensure!(
        edited.keys().all(|key| original.contains_key(key)),
        "Unknown section. Never enter passwords or tokens"
    );
    for key in original.keys() {
        ensure!(
            edited.get(key).is_some_and(Value::is_mapping),
            "Keep the {} mapping, using {{}} when empty",
            key.as_str().unwrap()
        );
    }
    let subscriptions = edited["contexts"].as_mapping().unwrap();
    let existing = contexts(doc)?;
    ensure!(
        subscriptions.len() == existing.len()
            && existing
                .iter()
                .all(|(name, _)| subscriptions.contains_key(name)),
        "Keep all context names. Add contexts in Configuration / Contexts"
    );
    let defaults = edited.get("default_senders").and_then(Value::as_mapping);
    if let Some(defaults) = defaults {
        ensure!(
            defaults.keys().all(|name| subscriptions.contains_key(name)),
            "Unknown context in default_senders"
        );
    }
    if let Some((key, group)) = file.accounts()
        && edited[key] != original[key]
    {
        doc[group] = account_table(group, edited[key].as_mapping().unwrap())?;
    }
    let field = file.source_field();
    for (name, item) in doc["contexts"].as_table_like_mut().unwrap().iter_mut() {
        let name = name.get();
        let context = item.as_table_like_mut().context("Invalid context")?;
        if subscriptions[name] != original["contexts"][name] {
            let mut ids = Array::new();
            for id in subscriptions[name]
                .as_sequence()
                .with_context(|| format!("Use a list for {name}"))?
            {
                ids.push(id.as_str().context("Use text IDs in subscription lists")?);
            }
            context.insert(field, toml_edit::value(ids));
        }
        if let Some(defaults) = defaults {
            match defaults.get(name) {
                Some(sender) if original["default_senders"][name] != *sender => {
                    let address = sender
                        .as_str()
                        .context("Use a From address in default_senders")?;
                    context.insert("default_sender", toml_edit::value(address));
                }
                None => {
                    context.remove("default_sender");
                }
                _ => {}
            }
        }
    }
    Ok(())
}
