//! User-editable sources and context descriptions. Secrets stay in the adapter.
//! The text and validated representation commit together, with an independent
//! revision so unrelated mailbox activity never invalidates an editor session.
use super::super::FINANCE;
use super::super::policy::{self, Processor};
use super::super::settings_schema::{self, MAX_BYTES, MAX_CONTEXTS, valid_id};
use super::*;
use std::collections::BTreeMap;
use toml_edit::{DocumentMut, Item};

fn host(s: &str) -> bool {
    s.len() <= 253
        && s.split('.').all(|label| {
            !label.is_empty()
                && label.len() <= 63
                && !label.starts_with('-')
                && !label.ends_with('-')
                && label
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || c == b'-')
        })
}

fn required<'a>(fields: &'a Item, field: &str) -> Result<&'a str> {
    fields
        .get(field)
        .and_then(Item::as_str)
        .filter(|s| !s.trim().is_empty() && s.len() <= 2048 && !s.chars().any(char::is_control))
        .with_context(|| format!("Provide {field}"))
}

fn account(
    section: &str,
    item: &Item,
    copies: &mut BTreeMap<String, String>,
    email_me: &mut BTreeMap<String, String>,
) -> Result<Option<Value>> {
    let mut value = json!({});
    for (field, v) in item
        .as_table_like()
        .context("Expected an account section")?
        .iter()
    {
        settings_schema::check_field(section, field)?;
        if field.ends_with("_port") {
            value[field] = json!(
                v.as_integer()
                    .filter(|n| (1..=65535).contains(n))
                    .context("Invalid port")?
            );
        } else if !matches!(field, "always_bcc" | "email_me_authserv_id") {
            value[field] = json!(required(item, field)?);
        }
    }
    if section == "mail" {
        let address = required(item, "address")?;
        if item.get("always_bcc").is_some() {
            let sender = drafts::bare_address(address).context("Use a bare From address")?;
            let copy = drafts::bare_address(required(item, "always_bcc")?)
                .context("Use a single bare email address for always_bcc")?;
            ensure!(
                copies.insert(sender, copy).is_none(),
                "Only one always_bcc setting is allowed per From address"
            );
        }
        // A server-provisioned sending identity doesn't require an IMAP
        // subscription. Keep it out of the mail worker.
        if value.as_object().unwrap().len() == 1 {
            let recipient = drafts::bare_address(address).context("Invalid From address")?;
            if item.get("email_me_authserv_id").is_some() {
                let server = required(item, "email_me_authserv_id")?;
                ensure!(host(server), "Use a hostname for email_me_authserv_id");
                ensure!(
                    email_me
                        .insert(recipient, server.to_ascii_lowercase())
                        .is_none(),
                    "Only one email_me_authserv_id is allowed per recipient"
                );
            }
            return Ok(None);
        }
        ensure!(
            item.get("email_me_authserv_id").is_none(),
            "Use email_me_authserv_id on an address-only entry for your primary mailbox"
        );
    }
    let cred = required(item, "credential_ref")?;
    ensure!(
        cred.len() <= 128
            && !cred.starts_with('.')
            && cred != "slack-token"
            && cred
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'.' | b'-')),
        "Use a credential reference name"
    );
    if section == "mail" {
        let address = required(item, "address")?;
        ensure!(
            address
                .split_once('@')
                .is_some_and(|(local, domain)| !local.is_empty()
                    && local.len() <= 64
                    && !local.contains(char::is_whitespace)
                    && host(domain)),
            "Invalid email address"
        );
        ensure!(
            host(required(item, "imap_host")?) && value["smtp_host"].as_str().is_none_or(host),
            "Invalid mail host"
        );
    } else {
        required(item, "username")?;
        let raw = required(item, "collection_url")?;
        let url = url::Url::parse(raw).ok().context("Invalid calendar URL")?;
        ensure!(
            url.scheme() == "https"
                && url.host_str().is_some_and(host)
                && url.username().is_empty()
                && url.password().is_none()
                && url.query().is_none()
                && url.fragment().is_none()
                && !raw.contains(['\\', ' ']),
            "Use an HTTPS calendar URL without credentials or queries"
        );
    }
    Ok(Some(value))
}

fn parse(text: &str, base: &[Policy], catalog: &Value) -> Result<Value> {
    ensure!(text.len() <= MAX_BYTES, "Settings too large");
    let doc = text
        .parse::<DocumentMut>()
        .map_err(|_| anyhow::anyhow!("Invalid settings TOML"))?;
    ensure!(
        doc.iter().all(
            |(name, item)| matches!(name, "contexts" | "mail" | "calendar") && item.is_table_like()
        ),
        "Use contexts, mail and calendar sections"
    );
    let mut config = json!({"contexts":{},"mail":{},"calendar":{}});
    let mut copies = BTreeMap::new();
    let mut email_me = BTreeMap::new();
    for group in ["mail", "calendar"] {
        if let Some(fields) = doc.get(group).and_then(Item::as_table_like) {
            for (name, item) in fields.iter() {
                ensure!(valid_id(name), "Invalid account ID");
                if let Some(account) = account(group, item, &mut copies, &mut email_me)
                    .with_context(|| format!("Check [{group}.{name}]"))
                    .map_err(|e| anyhow::anyhow!("{e:#}"))?
                {
                    config[group][name] = account;
                }
            }
        }
    }
    let contexts = doc
        .get("contexts")
        .and_then(Item::as_table_like)
        .context("Keep at least one context")?;
    ensure!(
        (1..=MAX_CONTEXTS).contains(&contexts.len()),
        "Keep 1–{MAX_CONTEXTS} contexts"
    );
    let mut order = vec![];
    for (name, item) in contexts.iter() {
        ensure!(
            valid_id(name) && name != "briefing",
            "Invalid context ID or reserved briefing context"
        );
        ensure!(
            item.as_table_like()
                .is_some_and(|fields| fields.iter().all(|(key, _)| matches!(
                    key,
                    "description" | "mail" | "calendars" | "slack" | "default_sender"
                ))),
            "Unknown field in [contexts.{name}]"
        );
        let desc = item
            .get("description")
            .and_then(Item::as_str)
            .context("Supply a description for each context")?;
        ensure!(
            settings_schema::valid_description(desc),
            "Invalid description in {name} (1–8000 characters)"
        );
        let mut context = json!({"description":desc});
        if let Some(value) = item.get("default_sender") {
            let sender = value
                .as_str()
                .and_then(drafts::bare_address)
                .with_context(|| {
                    format!("Use one bare email address for default_sender in [contexts.{name}]")
                })?;
            context["default_sender"] = json!(sender);
        }
        for (field, group) in [
            ("mail", "mail"),
            ("calendars", "calendar"),
            ("slack", "slack"),
        ] {
            let mut list = vec![];
            if let Some(values) = item.get(field) {
                for v in values
                    .as_array()
                    .context("Use an array of account or conversation IDs")?
                    .iter()
                {
                    let key = v.as_str().context("Expected a source ID")?;
                    ensure!(!list.contains(&key), "Duplicate {field} source in {name}");
                    ensure!(
                        base.iter()
                            .find(|p| p.name == name)
                            .is_none_or(|p| p.triage)
                            || field == "calendars",
                        "Choose a triage context for incoming messages"
                    );
                    let known = if field == "slack" {
                        catalog["conversations"].get(key).is_some()
                    } else {
                        config[group].get(key).is_some()
                    };
                    ensure!(
                        known,
                        "Unknown {field} source in {name}. Check the IDs in Configuration"
                    );
                    list.push(key);
                }
            }
            context[field] = json!(list);
        }
        config["contexts"][name] = context;
        order.push(name);
    }
    for p in base {
        if p.fallback
            || p.processor == Processor::Orders
            || p.ledger.as_deref() == Some("invoices")
            || !p.triage
            || base
                .iter()
                .any(|q| q.calendar_source.as_ref() == Some(&p.name))
        {
            ensure!(
                order.contains(&p.name.as_str()),
                "Keep the system context {}",
                p.name
            );
        }
    }
    config["order"] = json!(order);
    config["always_bcc"] = json!(copies);
    config["email_me"] = json!(email_me);
    Ok(config)
}

fn initial_description(p: &Policy) -> Result<String> {
    if let Some(text) = &p.description {
        return Ok(text.clone());
    }
    if p.ledger.as_deref() == Some("invoices") {
        return policy::starter()?
            .into_iter()
            .find(|starter| starter.name == FINANCE)
            .and_then(|starter| starter.description)
            .context("Missing default invoice description");
    }
    Ok(p.name.clone())
}

// Runtime settings determine the header once the mailbox worker has seeded
// the installation. Extend the persisted catalog once, under configure's
// routing lock, without resetting subscriptions, account choices or labels.
pub(super) fn ensure_finance(tx: &mut Transaction, base: &[Policy]) -> Result<()> {
    let Some(invoices) = base
        .iter()
        .find(|p| p.ledger.as_deref() == Some("invoices"))
    else {
        return Ok(());
    };
    let Some(row) = tx.query_opt(
        "SELECT context_document,context_settings FROM pilot.live
         WHERE context_settings IS NOT NULL AND NOT ((context_settings->'contexts') ? $1)
         FOR UPDATE",
        &[&FINANCE],
    )?
    else {
        // Fresh installations use seed(). Never replace an edited description.
        return Ok(());
    };
    let mut config: Value = row.get(1);
    let document = row
        .get::<_, Option<&str>>(0)
        .context("Missing settings document")?;
    let text = append_finance(document, &mut config, &initial_description(invoices)?)?;
    tx.execute(
        "UPDATE pilot.live SET context_settings=$1,context_document=$2,
            settings_revision=settings_revision+1",
        &[&config, &text],
    )?;
    tx.execute("UPDATE pilot.changes SET generation=generation+1", &[])?;
    Ok(())
}

fn append_finance(text: &str, config: &mut Value, description: &str) -> Result<String> {
    let order = config["order"]
        .as_array_mut()
        .context("Missing context order")?;
    ensure!(
        order.len() < MAX_CONTEXTS,
        "No room for the invoices context"
    );
    let mut doc = text
        .parse::<DocumentMut>()
        .map_err(|_| anyhow::anyhow!("Invalid stored context settings"))?;
    let contexts = doc["contexts"]
        .as_table_like_mut()
        .context("Missing contexts")?;
    ensure!(
        !contexts.contains_key(FINANCE) && !order.iter().any(|id| id == FINANCE),
        "Inconsistent invoices context settings"
    );
    let mut entry = toml_edit::Table::new();
    entry.insert("description", toml_edit::value(description));
    for field in ["mail", "calendars", "slack"] {
        entry.insert(field, toml_edit::value(toml_edit::Array::new()));
    }
    contexts.insert(FINANCE, Item::Table(entry));
    let updated = doc.to_string();
    ensure!(updated.len() <= MAX_BYTES, "Settings too large");
    order.push(json!(FINANCE));
    config["contexts"][FINANCE] = json!({
        "description": description, "mail": [], "calendars": [], "slack": []
    });
    Ok(updated)
}

pub(crate) fn policies(client: &mut impl GenericClient, base: &[Policy]) -> Result<Vec<Policy>> {
    let Some(order) = client
        .query_one("SELECT context_settings->'order' FROM pilot.live", &[])?
        .get::<_, Option<Value>>(0)
    else {
        return Ok(base.to_vec());
    };
    let mut active = vec![];
    for name in order.as_array().context("Missing context order")? {
        let name = name.as_str().context("Invalid context")?;
        active.push(
            base.iter()
                .find(|p| p.name == name)
                .cloned()
                .unwrap_or_else(|| Policy {
                    name: name.into(),
                    description: None,
                    triage: true,
                    gdpr_strict: false,
                    processor: Processor::Default,
                    ledger: None,
                    views: ["Triage", "Mail", "Task", "Briefing", "Calendar"]
                        .into_iter()
                        .map(String::from)
                        .collect(),
                    default_view: "Triage".into(),
                    on_update: false,
                    daily: false,
                    update_at: Some("06:00".into()),
                    fallback: false,
                    calendar_source: None,
                }),
        );
    }
    Ok(active)
}

fn stored(client: &mut impl GenericClient) -> Result<Value> {
    Ok(client
        .query_one("SELECT context_settings FROM pilot.live", &[])?
        .get::<_, Option<Value>>(0)
        .unwrap_or_else(|| json!({})))
}

pub(super) fn accounts(client: &mut impl GenericClient) -> Result<Value> {
    Ok(adapter_settings(stored(client)?))
}

fn adapter_settings(mut config: Value) -> Value {
    // The state service owns delivery preferences and Email Me trust decisions.
    config.as_object_mut().unwrap().remove("always_bcc");
    config.as_object_mut().unwrap().remove("email_me");
    if let Some(contexts) = config.get_mut("contexts").and_then(Value::as_object_mut) {
        for context in contexts.values_mut() {
            context.as_object_mut().unwrap().remove("default_sender");
        }
    }
    config
}

fn initial_document(base: &[Policy], descriptions: &BTreeMap<String, String>) -> Result<String> {
    let mut text = String::from(
        "# Shared reader settings. Use :config to edit sources and context descriptions.\n# Never enter passwords or tokens. Use the name of a provisioned credential.\n",
    );
    for p in base {
        let name = &p.name;
        let desc = descriptions
            .get(name)
            .filter(|s| !s.trim().is_empty())
            .cloned()
            .map_or_else(|| initial_description(p), Ok)?;
        text.push_str(&format!(
            "\n[contexts.{name}]\ndescription = {}\nmail = []\ncalendars = []\nslack = []\n",
            serde_json::to_string(&desc)?
        ));
    }
    Ok(text)
}

// Both callers hold the routing lock. Only the first successful seed wins.
fn seed_once(
    tx: &mut Transaction,
    base: &[Policy],
    descriptions: &BTreeMap<String, String>,
) -> Result<()> {
    if !tx
        .query_one("SELECT context_settings IS NULL FROM pilot.live", &[])?
        .get::<_, bool>(0)
    {
        return Ok(());
    }
    let text = initial_document(base, descriptions)?;
    let config = parse(&text, base, &Value::Null)?;
    tx.execute(
        "UPDATE pilot.live SET context_settings=$1,context_document=$2,settings_revision=1",
        &[&config, &text],
    )?;
    tx.execute("UPDATE pilot.changes SET generation=generation+1", &[])?;
    Ok(())
}

pub(super) fn seed_if_complete(tx: &mut Transaction, base: &[Policy]) -> Result<()> {
    // Older policies wait for descriptions from the mailbox worker.
    if base.iter().all(|p| p.description.is_some()) {
        seed_once(tx, base, &BTreeMap::new())?;
    }
    Ok(())
}

pub(super) fn seed(
    client: &mut Client,
    base: &[Policy],
    descriptions: BTreeMap<String, String>,
) -> Result<Value> {
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    seed_once(&mut tx, base, &descriptions)?;
    let result = accounts(&mut tx)?;
    tx.commit()?;
    Ok(result)
}

pub(crate) fn read(client: &mut Client) -> Result<Value> {
    let row = client.query_one(
        "SELECT context_document,settings_revision,slack_catalog,reply_senders FROM pilot.live",
        &[],
    )?;
    let catalog: Value = row.get::<_, Option<Value>>(2).unwrap_or_default();
    Ok(
        json!({"config":row.get::<_,Option<String>>(0).context("Waiting for the mailbox worker to initialize settings")?,
        "revision":row.get::<_,i64>(1),"channels":catalog["conversations"],"workspace":catalog["workspace"],
        "senders":row.get::<_,Vec<String>>(3)}),
    )
}

// A disconnected identity may be retained or removed, but never newly selected.
fn check_identities(config: &Value, before: &Value, senders: &[String]) -> Result<()> {
    for (name, context) in config["contexts"].as_object().unwrap() {
        if let Some(sender) = context["default_sender"].as_str() {
            ensure!(
                senders.iter().any(|s| s == sender)
                    || before["contexts"][name]["default_sender"] == sender,
                "Choose a configured default_sender for {name} in Mail Accounts"
            );
        }
    }
    for (key, field) in [
        ("always_bcc", "always_bcc"),
        ("email_me", "email_me_authserv_id"),
    ] {
        for (address, value) in config[key].as_object().unwrap() {
            ensure!(
                senders.contains(address) || before[key][address] == *value,
                "Choose a configured From address for {field} in Mail Accounts"
            );
        }
    }
    Ok(())
}

pub(crate) fn save(
    client: &mut Client,
    base: &[Policy],
    revision: i64,
    text: String,
) -> Result<Value> {
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720003)", &[])?;
    let current = tx.query_one(
        "SELECT settings_revision,slack_catalog,reply_senders FROM pilot.live FOR UPDATE",
        &[],
    )?;
    ensure!(
        revision > 0 && revision == current.get::<_, i64>(0),
        "Settings changed. Review the current version alongside your edits."
    );
    let mut catalog = current
        .get::<_, Option<Value>>(1)
        .unwrap_or_else(|| json!({"conversations":{}}));
    // Keep unavailable subscriptions removable even if discovery no longer lists them.
    for row in tx.query(
        "SELECT DISTINCT channel_id FROM pilot.slack_subscriptions",
        &[],
    )? {
        let id: String = row.get(0);
        if catalog["conversations"].get(&id).is_none() {
            catalog["conversations"][&id] = json!("Unavailable");
        }
    }
    let config = parse(&text, base, &catalog)?;
    let before = stored(&mut tx)?;
    let senders: Vec<String> = current.get("reply_senders");
    check_identities(&config, &before, &senders)?;
    if before["always_bcc"] != config["always_bcc"] {
        tx.execute("UPDATE pilot.changes SET generation=generation+1", &[])?;
    }
    let order = config["order"]
        .as_array()
        .unwrap()
        .iter()
        .map(|n| n.as_str().unwrap())
        .collect::<Vec<_>>();
    for row in tx.query(
        "SELECT name FROM pilot.contexts WHERE NOT archived AND NOT (name=ANY($1)) FOR UPDATE",
        &[&order],
    )? {
        super::super::sessions::ensure_clear(&mut tx, row.get(0))?;
    }
    tx.execute("UPDATE pilot.contexts SET archived=true,requested_at=NULL WHERE NOT archived AND NOT (name=ANY($1))",&[&order])?;
    for name in &order {
        tx.execute("INSERT INTO pilot.contexts(name,managed,update_at) VALUES($1,true,'06:00') ON CONFLICT(name) DO UPDATE SET archived=false WHERE pilot.contexts.archived",&[name])?;
    }
    tx.execute("UPDATE pilot.live SET context_settings=$1,context_document=$2,settings_revision=settings_revision+1",&[&config,&text])?;
    tx.execute("DELETE FROM pilot.slack_subscriptions", &[])?;
    for name in &order {
        for channel in config["contexts"][name]["slack"].as_array().unwrap() {
            tx.execute(
                "INSERT INTO pilot.slack_subscriptions VALUES($1,$2,$3)",
                &[name, &catalog["workspace_id"].as_str(), &channel.as_str()],
            )?;
        }
    }
    super::super::sessions::enroll(&mut tx)?;
    super::slack::reroute(&mut tx)?;
    super::accounts::reconcile(&mut tx, &config)?;
    tx.commit()?;
    Ok(json!({"catalog_changed":before["order"]!=config["order"]}))
}

pub(super) fn catalog(
    client: &mut Client,
    workspace_id: String,
    workspace: String,
    conversations: Vec<Value>,
) -> Result<Value> {
    ensure!(
        workspace_id.len() <= 64
            && !workspace_id.is_empty()
            && workspace_id.bytes().all(|c| c.is_ascii_alphanumeric()),
        "Invalid Slack workspace"
    );
    let mut labels = BTreeMap::new();
    for row in &conversations {
        let id = row["id"].as_str().context("Conversation ID")?;
        let label = row["label"].as_str().context("Conversation label")?;
        ensure!(
            !id.is_empty()
                && id.len() <= 64
                && id.bytes().all(|b| b.is_ascii_alphanumeric())
                && label.len() <= 512,
            "Invalid conversation"
        );
        labels.insert(id, label);
    }
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    ensure!(
        tx.query_opt(
            "SELECT 1 FROM pilot.slack_subscriptions WHERE workspace_id<>$1 LIMIT 1",
            &[&workspace_id]
        )?
        .is_none(),
        "Disconnect previous Slack subscriptions first"
    );
    let data = json!({"workspace_id":workspace_id,"workspace":workspace,"conversations":labels});
    tx.execute(
        "UPDATE pilot.live SET slack_catalog=$1 WHERE slack_catalog IS DISTINCT FROM $1",
        &[&data],
    )?;
    tx.commit()?;
    Ok(json!(true))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn starter_settings_require_no_credentials_or_worker_descriptions() {
        let policies = policy::starter().unwrap();
        let text = initial_document(&policies, &BTreeMap::new()).unwrap();
        let config = parse(&text, &policies, &Value::Null).unwrap();
        assert_eq!(config["order"], json!(["misc", "invoices", "orders"]));
        for field in ["mail", "calendar", "always_bcc", "email_me"] {
            assert_eq!(config[field], json!({}));
        }
        for p in policies {
            let context = &config["contexts"][p.name];
            assert_eq!(context["description"], p.description.unwrap());
            for field in ["mail", "calendars", "slack"] {
                assert_eq!(context[field], json!([]));
            }
        }
    }

    #[test]
    fn email_me_is_an_opt_in_on_a_configured_primary_address_only() {
        let text = "[contexts.home]\ndescription = 'Home'\n[mail.primary]\naddress = 'Alex+Watch@EXAMPLE.test'\n";
        let settings = |fields: &str| parse(&format!("{text}{fields}"), &[], &Value::Null);
        let rule = "email_me_authserv_id = 'MX.example.TEST'\n";
        let config = settings(rule).unwrap();
        assert_eq!(
            config["email_me"],
            json!({"Alex+Watch@example.test":"mx.example.test"})
        );
        assert_eq!(config["mail"], json!({}));
        assert!(adapter_settings(config.clone()).get("email_me").is_none());
        let old = json!({"contexts":{"home":{}}});
        assert!(check_identities(&config, &old, &[]).is_err());
        check_identities(&config, &old, &["Alex+Watch@example.test".into()]).unwrap();
        check_identities(&config, &config, &[]).unwrap();
        check_identities(&settings("").unwrap(), &config, &[]).unwrap();
        let changed = settings("email_me_authserv_id = 'mx2.example.test'").unwrap();
        assert!(check_identities(&changed, &config, &[]).is_err());
        for invalid in [
            "''",
            "'mx..example'",
            "'-mx.test'",
            "'mx.test; dkim=pass'",
            "'*'",
            "1",
        ] {
            assert!(settings(&format!("email_me_authserv_id = {invalid}")).is_err());
        }
        assert!(
            settings(&format!(
                "{rule}imap_host = 'mx.test'\ncredential_ref = 'extra'"
            ))
            .is_err()
        );
        assert!(
            settings(&format!(
                "{rule}[mail.second]\naddress = 'Alex+Watch@example.test'\n{rule}"
            ))
            .is_err()
        );
    }

    #[test]
    fn invoices_upgrade_keeps_existing_sources_descriptions_and_order() {
        let text = r#"# Keep this comment
[contexts.home]
description = "Private"
default_sender = "me@example.test"
slack = ["C012"]
[contexts.z]
description = 'My own description'
[mail.primary]
address = "me@example.test"
always_bcc = "archive@example.test"
email_me_authserv_id = "mx.example.test"
"#;
        let catalog = json!({"conversations":{"C012":"Work"}});
        let before = parse(text, &[], &catalog).unwrap();
        let mut config = before.clone();
        let mut invoices = policy::starter().unwrap().remove(1);
        let description = invoices.description.take().unwrap();
        assert_eq!(initial_description(&invoices).unwrap(), description);
        let result = append_finance(text, &mut config, &description).unwrap();
        assert!(result.contains("# Keep this comment"));
        assert!(result.contains("description = 'My own description'"));
        assert_eq!(parse(&result, &[], &catalog).unwrap(), config);
        assert_eq!(config["order"], json!(["home", "z", "invoices"]));
        assert_eq!(config["contexts"]["home"], before["contexts"]["home"]);
        assert_eq!(config["always_bcc"], before["always_bcc"]);
        assert_eq!(config["email_me"], before["email_me"]);
        assert_eq!(config["contexts"][FINANCE]["description"], description);
        assert!(config["contexts"][FINANCE].get("default_sender").is_none());
    }

    #[test]
    fn default_sender_is_optional_and_preserves_local_part() {
        let text =
            "[contexts.office]\ndescription = 'Office'\n[contexts.home]\ndescription = 'Home'\n";
        let settings = |value: &str| {
            parse(
                &format!("{text}default_sender = {value}"),
                &[],
                &Value::Null,
            )
        };
        let config = settings("'Alex+Test@EXAMPLE.test'").unwrap();
        assert_eq!(
            config["contexts"]["home"]["default_sender"],
            "Alex+Test@example.test"
        );
        assert!(config["contexts"]["office"].get("default_sender").is_none());
        for invalid in [
            "''",
            "'Alex <alex@example.test>'",
            "'a@b.test,c@d.test'",
            "[]",
        ] {
            assert!(settings(invalid).is_err());
        }
    }
}
