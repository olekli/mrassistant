//! Additional IMAP accounts have independent, read-only cursors. The adapter
//! authenticates the endpoint and reads MIME. The state service owns routing,
//! local review state and sanitized reader projections, never the credentials.
use super::*;
use crate::prototype::mail::mailbox;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Mail {
    account: String,
    settings: Value,
    validity: i64,
    initial: Option<i64>,
    through: Option<i64>,
    delivery: Option<Delivery>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Delivery {
    uid: i64,
    mail: Incoming,
    parents: Vec<String>,
    body: String,
    details: Value,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Calendar {
    account: String,
    settings: Value,
    events: Option<Vec<calendar::Appointment>>,
}

fn owners<'a>(config: &'a Value, field: &str, name: &str) -> Vec<&'a str> {
    config["contexts"]
        .as_object()
        .into_iter()
        .flatten()
        .filter(|(_, c)| {
            c[field]
                .as_array()
                .is_some_and(|a| a.iter().any(|v| v == name))
        })
        .map(|(id, _)| id.as_str())
        .collect()
}

// Configuration order breaks ties between eligible mail subscribers. The
// contexts object itself is keyed by name, which would give alphabetical order.
fn mail_owners(config: &Value, account: &str) -> Vec<String> {
    let subscribers = owners(config, "mail", account);
    config["order"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .filter(|name| subscribers.contains(name))
        .map(str::to_owned)
        .collect()
}

fn validate(tx: &mut Transaction, kind: &str, name: &str, account: &Value) -> Result<Value> {
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    let config = settings::accounts(tx)?;
    ensure!(
        account.is_object() && config[kind][name] == *account,
        "Account changed during sync"
    );
    Ok(config)
}

fn inbox_binding(account: &Value) -> Result<String> {
    digest(&(
        &account["address"],
        &account["imap_host"],
        account["imap_port"].as_i64().unwrap_or(993),
    ))
}

fn calendar_binding(account: &Value) -> Result<String> {
    digest(&(&account["username"], &account["collection_url"]))
}

pub(super) fn mail(client: &mut Client, request: Mail, finance_enabled: bool) -> Result<Value> {
    let Mail {
        account,
        settings,
        validity,
        initial,
        through,
        delivery,
    } = request;
    let mut tx = client.transaction()?;
    let config = validate(&mut tx, "mail", &account, &settings)?;
    let contexts = mail_owners(&config, &account);
    ensure!(!contexts.is_empty(), "Account is not subscribed");
    let binding = inbox_binding(&settings)?;
    if let Some(baseline) = initial {
        ensure!(
            through.is_none() && delivery.is_none(),
            "Unexpected import with checkpoint"
        );
        tx.execute(
            "INSERT INTO pilot.account_inboxes(account,binding,validity,last_uid)
            VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING",
            &[&account, &binding, &validity, &baseline],
        )?;
    }
    let previous: i64 = tx
        .query_opt(
            "SELECT last_uid FROM pilot.account_inboxes
         WHERE account=$1 AND binding=$2 AND validity=$3 FOR UPDATE",
            &[&account, &binding, &validity],
        )?
        .context("Changed IMAP identity or UIDVALIDITY. Use a new account ID")?
        .get(0);
    let next = match (delivery, through) {
        (Some(row), None) => {
            let uid = row.uid;
            if uid > previous {
                capture(&mut tx, &account, validity, contexts, row, finance_enabled)?;
            }
            uid
        }
        (None, Some(through)) => through,
        (None, None) if initial.is_some() => previous,
        _ => anyhow::bail!("Invalid INBOX checkpoint"),
    };
    if next > previous {
        tx.execute(
            "UPDATE pilot.account_inboxes SET last_uid=$2 WHERE account=$1",
            &[&account, &next],
        )?;
    }
    tx.commit()?;
    Ok(json!(previous.max(next)))
}

fn capture(
    tx: &mut Transaction,
    account: &str,
    validity: i64,
    contexts: Vec<String>,
    row: Delivery,
    finance_enabled: bool,
) -> Result<()> {
    let Delivery {
        uid,
        mut mail,
        parents,
        body,
        details,
    } = row;
    ensure!(
        mail.id.len() <= 998
            && mail.fingerprint.len() == 64
            && mail.fingerprint.bytes().all(|b| b.is_ascii_hexdigit())
            && mail.summary.is_empty()
            && mail.invoice_files.is_empty()
            && !mail.invoice_pending
            && parents.len() <= 64
            && body.len() <= 241000
            && details.is_object()
            && (-62135596800..253402300800).contains(&mail.timestamp),
        "Invalid additional account mail"
    );
    let address = mailbox(&mail.from);
    if tx
        .query_opt(
            "SELECT 1 FROM pilot.ignored_senders WHERE address=$1",
            &[&address],
        )?
        .is_some()
    {
        return Ok(());
    }

    // Keep RFC identities account-local, even when two mailboxes contain
    // identical copies. Never infer threading from the primary inbox.
    let external = (!mail.id.is_empty()).then(|| mail.id.clone());
    mail.id = format!("imap:{account}:{validity}:{uid}");
    let ancestor = tx.query_opt(
        "SELECT (array_agg(m.thread_id))[1] FROM pilot.account_messages a
        JOIN pilot.messages m ON m.id=a.message_id
        WHERE a.account=$1 AND a.external_id=ANY($2)
          AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
        GROUP BY a.external_id HAVING count(*)=1
        ORDER BY array_position($2,a.external_id) LIMIT 1",
        &[&account, &parents],
    )?;
    // Apply the same strict policy and one-owner choice as primary mail.
    // Only a task whose context still subscribes can follow its thread.
    db::insert_mail(tx, &mail, ancestor.map(|r| r.get(0)), &contexts, "")?;
    let headers = json!(&mail);
    // NULL primary UID and external_id prevent both flag collisions and
    // cross-account reply inheritance. No mail model jobs for these sources.
    tx.execute(
        "INSERT INTO pilot.sources(local_key,message_id,fingerprint,parents,historical,
           archive_only,headers,sender,routed,summarized,extracted)
         VALUES($1,$1,$2,'{}',false,false,$3,$4,true,true,true)",
        &[&mail.id, &mail.fingerprint, &headers, &address],
    )?;
    tx.execute(
        "INSERT INTO pilot.account_messages(message_id,account,uid,external_id,body,details)
        VALUES($1,$2,$3,$4,$5,$6)",
        &[&mail.id, &account, &uid, &external, &body, &details],
    )?;
    if finance_enabled {
        finance::from_subject(tx, &mail)?;
    }
    Ok(())
}

pub(super) fn calendar(client: &mut Client, request: Calendar) -> Result<Value> {
    let Calendar {
        account,
        settings,
        events,
    } = request;
    let mut tx = client.transaction()?;
    let config = validate(&mut tx, "calendar", &account, &settings)?;
    let contexts = owners(&config, "calendars", &account);
    ensure!(!contexts.is_empty(), "Calendar is not subscribed");
    let name = format!("caldav:{account}");
    let result = calendar::store(&mut tx, &name, &contexts, events)?;
    tx.execute(
        "UPDATE pilot.calendars SET account_binding=$2 WHERE name=$1",
        &[&name, &calendar_binding(&settings)?],
    )?;
    tx.commit()?;
    Ok(result)
}

// Called under the same advisory lock as capture during a settings commit.
// A changed endpoint must never expose an old collection in another context.
pub(in super::super) fn reconcile(tx: &mut impl GenericClient, config: &Value) -> Result<()> {
    tx.query_one("SELECT pg_advisory_xact_lock(18720003)", &[])?;
    for row in tx.query(
        "SELECT name,account_binding FROM pilot.calendars WHERE account_binding IS NOT NULL",
        &[],
    )? {
        let calendar: &str = row.get(0);
        let id = calendar
            .strip_prefix("caldav:")
            .context("Unexpected calendar name")?;
        let targets = owners(config, "calendars", id);
        if targets.is_empty() || calendar_binding(&config["calendar"][id])? != row.get::<_, &str>(1)
        {
            tx.execute(
                "DELETE FROM pilot.appointments WHERE calendar=$1 AND issue_id IS NULL",
                &[&calendar],
            )?;
            tx.execute("DELETE FROM pilot.calendars WHERE name=$1", &[&calendar])?;
        } else {
            tx.execute(
                "UPDATE pilot.calendars SET contexts=$2 WHERE name=$1 AND contexts<>$2",
                &[&calendar, &targets],
            )?;
        }
    }
    for row in tx.query("SELECT account,binding FROM pilot.account_inboxes", &[])? {
        let account: &str = row.get(0);
        let targets = mail_owners(config, account);
        let settings = &config["mail"][account];
        ensure!(
            settings.is_null() || inbox_binding(settings)? == row.get::<_, &str>(1),
            "Use a new account ID for a different IMAP mailbox"
        );
        // Keep still-valid assignments, including legacy shared messages and
        // their old invoice labels. Only reroute pending mail when an owner
        // leaves or a strict subscription takes precedence.
        tx.execute(
            "WITH pending AS (
             SELECT m.id
             FROM pilot.account_messages a JOIN pilot.messages m ON m.id=a.message_id
             WHERE a.account=$1 AND NOT a.manual AND m.issue_id IS NULL
              AND m.disposition IS NULL AND NOT (m.headers->>'seen')::boolean
            ), archived AS (
             UPDATE pilot.sources s SET archive_only=(cardinality($2::text[])=0)
             WHERE s.message_id IN (SELECT id FROM pending)
            )
            UPDATE pilot.messages m SET contexts=ARRAY(
                SELECT c.name FROM pilot.contexts c WHERE c.name=ANY($2)
                ORDER BY c.gdpr_strict DESC,array_position($2,c.name) LIMIT 1
             ),excluded_contexts=ARRAY(
                SELECT c.name FROM pilot.contexts c WHERE c.name=ANY($2) AND NOT c.gdpr_strict
             ),revision=revision+1 FROM pending p
             WHERE m.id=p.id AND cardinality($2)>0
              AND (NOT array_remove(m.contexts,'invoices') <@ $2
                OR (pilot.strict_contexts($2) AND NOT pilot.strict_contexts(m.contexts)))",
            &[&account, &targets],
        )?;
    }
    Ok(())
}
