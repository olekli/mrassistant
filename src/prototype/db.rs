use super::{DB_ENV, Incoming, Message, Review, Snapshot, Status, mail};
use super::{ORDERS, live, orders, policy::Policy};
use anyhow::{Context, Result, ensure};
use postgres::{Client, Config, GenericClient, IsolationLevel, NoTls, Transaction};
use r2d2_postgres::{PostgresConnectionManager, r2d2};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::fs;
use std::io::Write;
use std::os::unix::fs::DirBuilderExt;
use std::path::Path;
use std::time::Duration;
use uuid::Uuid;

pub(super) type Pool = r2d2::Pool<PostgresConnectionManager<NoTls>>;
// The SMTP transport writes this RFC Message-ID. Only a positive receipt
// and an exact mailbox match establish that an inbox delivery is our copy.
// In particular, neither a From address nor a Bcc preference is evidence.
pub(super) const SENT_MAIL: &str = "SELECT id,source,sender,
    'reply.'||id::text||'@'||split_part(sender,'@',2) AS external_id
    FROM pilot.drafts WHERE state='sent'";

// A copy can inherit the original task before the SMTP receipt arrives.
// Hide only that automatic link when the virtual reply already represents
// it. Preserve an explicit decision, note, or association to another task.
pub(super) const AUTO_REPLY_LINK: &str = "sent.source IS NOT NULL
    AND m.disposition IS NULL AND m.reviewed_at IS NULL AND m.message_note IS NULL
    AND cardinality(m.reviewed_contexts)=0 AND m.route='thread'
    AND EXISTS (SELECT FROM pilot.messages original
        JOIN pilot.draft_scope v ON v.id=sent.id AND v.task_key IS NOT NULL
        WHERE original.id=sent.source AND original.thread_id=m.thread_id
        AND original.issue_id=m.issue_id)";

const MIGRATIONS: &[&str] = &[
    include_str!("001.sql"),
    include_str!("002.sql"),
    include_str!("003.sql"),
    include_str!("004.sql"),
    include_str!("005.sql"),
    include_str!("006.sql"),
    include_str!("007.sql"),
    include_str!("008.sql"),
    include_str!("009.sql"),
    include_str!("010.sql"),
    include_str!("011.sql"),
    include_str!("012.sql"),
    include_str!("013.sql"),
    include_str!("014.sql"),
    include_str!("015.sql"),
    include_str!("016.sql"),
    include_str!("017.sql"),
    include_str!("018.sql"),
    include_str!("019.sql"),
    include_str!("020.sql"),
    include_str!("021.sql"),
    include_str!("022.sql"),
    include_str!("023.sql"),
    include_str!("024.sql"),
    include_str!("025.sql"),
    include_str!("026.sql"),
    include_str!("027.sql"),
    include_str!("028.sql"),
    include_str!("029.sql"),
    include_str!("030.sql"),
    include_str!("031.sql"),
    include_str!("032.sql"),
    include_str!("033.sql"),
];

mod review;
pub(super) use review::{apply_review, email_me_deadline, note_deadline};

// Each version authenticates the complete ordered prefix, including v1 databases.
fn checksum(version: usize) -> String {
    let mut digest = Sha256::new();
    for sql in &MIGRATIONS[..version] {
        digest.update(sql);
    }
    format!("{:x}", digest.finalize())
}

pub(super) fn config() -> Result<Config> {
    let url =
        std::env::var(DB_ENV).context("Set MRASSISTANT_PROTOTYPE_DATABASE_URL for the server")?;
    let mut config: Config = url
        .parse()
        .map_err(|_| anyhow::anyhow!("Invalid pilot database connection string"))?;
    ensure!(
        config.get_dbname().is_some_and(
            |db| db == "mrassistant_prototype" || db.starts_with("mrassistant_prototype_")
        ),
        "Use a dedicated database named mrassistant_prototype or mrassistant_prototype_<suffix>"
    );
    config
        .connect_timeout(Duration::from_secs(5))
        .application_name("mrassistant-prototype")
        .options("-c statement_timeout=10000 -c lock_timeout=5000 -c timezone=UTC");
    Ok(config)
}

pub(super) fn pool(cfg: Config) -> Result<Pool> {
    Ok(r2d2::Pool::builder()
        .max_size(6)
        .min_idle(Some(1))
        .connection_timeout(Duration::from_secs(5))
        .build(PostgresConnectionManager::new(cfg, NoTls))?)
}

fn installation(dir: &Path) -> Result<Uuid> {
    super::check_dir(dir)?;
    Ok(fs::read_to_string(dir.join(".prototype"))?.trim().parse()?)
}

fn installed(client: &mut impl GenericClient, home: Uuid) -> Result<usize> {
    let Some(row) = client.query_opt(
        "SELECT version, checksum, home FROM pilot.installation",
        &[],
    )?
    else {
        return Ok(0);
    };
    let version = row.get::<_, i32>(0) as usize;
    ensure!(
        (1..=MIGRATIONS.len()).contains(&version) && row.get::<_, String>(1) == checksum(version),
        "Incompatible pilot migration"
    );
    ensure!(
        row.get::<_, Uuid>(2) == home,
        "Pilot directory and database do not match"
    );
    Ok(version)
}

pub(super) fn verify(client: &mut impl GenericClient, dir: &Path) -> Result<()> {
    ensure!(
        installed(client, installation(dir)?)? == MIGRATIONS.len(),
        "Run prototype migrate before starting the pilot"
    );
    Ok(())
}

pub(super) fn migrate(dir: &Path) -> Result<()> {
    let mut client = config()?.connect(NoTls)?;
    if !dir.try_exists()? {
        fs::DirBuilder::new().mode(0o700).create(dir)?;
    }
    let marker = dir.join(".prototype");
    if !marker.try_exists()? {
        super::policy::check_new_dir(dir)?;
        let mut temp = tempfile::NamedTempFile::new_in(dir)?;
        writeln!(temp, "{}", Uuid::new_v4())?;
        temp.persist_noclobber(&marker)?;
    }
    let home = installation(dir)?;
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720001)", &[])?;
    tx.batch_execute(
        "CREATE SCHEMA IF NOT EXISTS pilot;
        CREATE TABLE IF NOT EXISTS pilot.installation (
            version integer PRIMARY KEY, checksum text NOT NULL, home uuid NOT NULL UNIQUE
        )",
    )?;
    let current = installed(&mut tx, home)?;
    for (index, sql) in MIGRATIONS.iter().enumerate().skip(current) {
        tx.batch_execute(sql)?;
        tx.execute(
            "INSERT INTO pilot.installation VALUES ($1,$2,$3)
             ON CONFLICT (home) DO UPDATE SET version=excluded.version,checksum=excluded.checksum",
            &[&((index + 1) as i32), &checksum(index + 1), &home],
        )?;
    }
    verify(&mut tx, dir)?;
    tx.commit()?;
    println!("Pilot schema version {} ready", MIGRATIONS.len());
    Ok(())
}

pub(super) fn context(client: &mut impl GenericClient, name: &str) -> Result<bool> {
    Ok(client
        .query_opt(
            "SELECT 1 FROM pilot.contexts WHERE name=$1 AND NOT archived",
            &[&name],
        )?
        .is_some())
}

fn existing(
    tx: &mut Transaction,
    id: &str,
    fingerprint: &str,
    from: &str,
) -> Result<Option<Value>> {
    if let Some(address) = mail::mailbox(from)
        && tx
            .query_opt(
                "SELECT 1 FROM pilot.ignored_senders WHERE address=$1",
                &[&address],
            )?
            .is_some()
    {
        return Ok(Some(
            json!({"known":true, "route":"ignore-sender", "id":id}),
        ));
    }
    let Some(row) = tx.query_opt(
        "SELECT fingerprint, route FROM pilot.messages WHERE id=$1",
        &[&id],
    )?
    else {
        return Ok(None);
    };
    ensure!(
        row.get::<_, String>(0) == fingerprint,
        "Message ID collision. Check the original source"
    );
    Ok(Some(
        json!({"known":true, "route":row.get::<_,String>(1), "id":id}),
    ))
}

pub(super) fn thread(tx: &mut Transaction, siblings: &[String]) -> Result<Option<Uuid>> {
    let threads = tx.query(
        "SELECT DISTINCT thread_id FROM pilot.messages WHERE id=ANY($1)
           AND coalesce(disposition,'') NOT IN ('ignore','ignore-sender') LIMIT 2",
        &[&siblings],
    )?;
    ensure!(
        threads.len() <= 1,
        "Conflicting thread history. Review the merged messages"
    );
    Ok(threads.first().map(|r| r.get(0)))
}

pub(super) fn route(
    client: &mut Client,
    id: &str,
    fingerprint: &str,
    siblings: &[String],
    from: &str,
) -> Result<Value> {
    let mut tx = client.transaction()?;
    if let Some(record) = existing(&mut tx, id, fingerprint, from)? {
        return Ok(record);
    }
    Ok(json!({"known":false,"inherit":thread(&mut tx,siblings)?.is_some()}))
}

// Resolve membership at insertion only. Old messages and thread defaults
// may have several labels, even when the new classifier returns just one.
fn destination(
    tx: &mut Transaction,
    candidates: &[String],
    task_context: Option<&str>,
    fallback: &str,
) -> Result<(String, Vec<String>)> {
    if let [only] = candidates {
        return Ok((only.clone(), vec![]));
    }
    ensure!(!candidates.is_empty(), "Missing routing evidence");
    // Rank before narrowing. A less restrictive label must never win over
    // a strict one. Preserve the existing explanation for excluded labels.
    let ranked = tx.query(
        "SELECT c.name, c.gdpr_strict
         FROM unnest($1::text[]) WITH ORDINALITY AS tag(name,pos)
         JOIN pilot.contexts c ON c.name=tag.name
         ORDER BY c.gdpr_strict DESC, (c.name=$2) DESC NULLS LAST,
                  (c.name=$3), (c.ledger IS NOT DISTINCT FROM 'invoices'), tag.pos",
        &[&candidates, &task_context, &fallback],
    )?;
    ensure!(ranked.len() == candidates.len(), "Unknown context");
    let excluded = if ranked[0].get::<_, bool>(1) {
        ranked
            .iter()
            .filter(|r| !r.get::<_, bool>(1))
            .map(|r| r.get(0))
            .collect()
    } else {
        vec![]
    };
    Ok((ranked[0].get(0), excluded))
}

pub(super) fn insert_mail(
    tx: &mut Transaction,
    mail: &Incoming,
    ancestor: Option<Uuid>,
    tags: &[String],
    fallback: &str,
) -> Result<String> {
    let thread = ancestor.unwrap_or_else(Uuid::new_v4);
    let (context, excluded, issue, route) = if ancestor.is_some() {
        let row = tx.query_one(
            "SELECT t.contexts,t.excluded_contexts,i.context,t.issue_id
             FROM pilot.threads t LEFT JOIN pilot.issues i ON t.issue_id=i.id WHERE t.id=$1",
            &[&thread],
        )?;
        let task_context: Option<&str> = row.get(2);
        // Initial imports may supply message-specific labels instead of the
        // inherited route. Never carry a task across a context boundary.
        let (context, excluded) = if tags.is_empty() {
            let previous: Vec<String> = row.get(0);
            let (name, _) = destination(tx, &previous, task_context, fallback)?;
            (name, row.get(1))
        } else {
            destination(tx, tags, task_context, fallback)?
        };
        let issue: Option<Uuid> = if Some(context.as_str()) == task_context {
            row.get(3)
        } else {
            None
        };
        (context, excluded, issue, "thread")
    } else {
        let (context, excluded) = destination(tx, tags, None, fallback)?;
        tx.execute(
            "INSERT INTO pilot.threads(id,contexts,excluded_contexts) VALUES($1,ARRAY[$2::text],$3)",
            &[&thread,&context,&excluded],
        )?;
        (context, excluded, None, "classified")
    };
    tx.execute(
        "INSERT INTO pilot.messages(id,fingerprint,thread_id,route,headers,sent_at,contexts,excluded_contexts,issue_id)
         VALUES($1,$2,$3,$4,$5,$6,ARRAY[$7::text],$8,$9)",
        &[&mail.id,&mail.fingerprint,&thread,&route,&json!(mail),&mail.timestamp,&context,&excluded,&issue],
    )?;
    Ok(context)
}

pub(super) fn ingest(
    client: &mut Client,
    msg: Incoming,
    siblings: Vec<String>,
    contexts: Vec<String>,
    facts: Value,
    process_orders: bool,
) -> Result<Value> {
    ensure!(
        !msg.id.is_empty() && !msg.id.chars().any(char::is_control),
        "Missing or invalid message ID"
    );
    let mut tx = client.transaction()?;
    // One pilot mailbox. Re-evaluate the worker's pre-classification lookup
    // under the routing lock to handle racing arrivals and retries.
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    if let Some(record) = existing(&mut tx, &msg.id, &msg.fingerprint, &msg.from)? {
        return Ok(record);
    }
    let ancestor = thread(&mut tx, &siblings)?;
    let (source, tags) = if ancestor.is_some() {
        ("thread", &[][..])
    } else {
        ("classified", contexts.as_slice())
    };
    ensure!(
        tags.iter().enumerate().all(|(i, c)| !tags[..i].contains(c)),
        "Duplicate routing evidence"
    );
    let context = insert_mail(&mut tx, &msg, ancestor, tags, "")?;
    // Keep extracted facts available for a later context correction. A
    // message becomes ledger evidence only through its effective membership.
    orders::record(&mut tx, &msg.id, &facts)?;
    if process_orders && context == ORDERS {
        orders::reconcile(&mut tx)?;
    }
    tx.commit()?;
    Ok(json!({"known":false,"route":source,"id":msg.id}))
}

pub(super) fn review(
    client: &mut Client,
    review: &Review,
    process_orders: bool,
    policies: Option<&[Policy]>,
) -> Result<Value> {
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    let replay = tx
        .query_opt(
            "SELECT 1 FROM pilot.commands WHERE id=$1",
            &[&review.request_id],
        )?
        .is_some();
    let receipt = apply_review(&mut tx, review, None)?;
    if replay {
        return Ok(receipt);
    }
    if let Some(policies) = policies {
        if review.message_id.starts_with("slack:") {
            live::slack::reviewed(
                &mut tx,
                &review.message_id,
                receipt["action"].as_str().unwrap_or_default(),
            )?;
            tx.commit()?;
            return Ok(receipt);
        }
        live::review(&mut tx, review, policies)?;
    }
    let action = receipt["action"].as_str();
    if process_orders
        && matches!(
            action,
            Some(
                "add-context"
                    | "wrong-context"
                    | "ignore"
                    | "ignore-sender"
                    | "link-order"
                    | "reassign-order"
                    | "unlink-order"
            )
        )
    {
        orders::reconcile(&mut tx)?;
    } else if matches!(action, Some("wrong-context" | "ignore" | "ignore-sender")) {
        orders::cleanup(&mut tx)?;
    }
    tx.commit()?;
    Ok(receipt)
}

// A pending document lives on the durable message, separately from its
// links and review. Never hold the routing lock while extracting MIME parts.
// Check membership again when publishing the result of a slow extraction.
pub(super) fn archive_pending(client: &mut Client, dir: &Path) -> Result<()> {
    for row in client.query(
        "SELECT id,fingerprint FROM pilot.messages WHERE $1=ANY(contexts)
            AND coalesce(disposition,'') NOT IN ('ignore','ignore-sender')
            AND headers @> '{\"invoice_pending\":true}'",
        &[&ORDERS],
    )? {
        let id: &str = row.get(0);
        let fingerprint: &str = row.get(1);
        let files = match mail::archive_invoices(dir, id, fingerprint) {
            Ok(files) => files,
            Err(error) => {
                eprintln!("Invoice storage delayed ({error})");
                continue;
            }
        };
        client.execute(
            "UPDATE pilot.messages SET headers=(headers-'invoice_pending') || $3::jsonb
                WHERE id=$1 AND fingerprint=$2 AND $4=ANY(contexts)
                AND coalesce(disposition,'') NOT IN ('ignore','ignore-sender')
                AND headers @> '{\"invoice_pending\":true}'",
            &[&id, &fingerprint, &json!({"invoice_files":files}), &ORDERS],
        )?;
    }
    Ok(())
}

pub(super) fn begin_command(tx: &mut Transaction, id: Uuid, digest: &str) -> Result<Option<Value>> {
    // ON CONFLICT waits for an in-flight identical command. Both the receipt
    // and all its effects disappear on rollback.
    if tx.execute(
        "INSERT INTO pilot.commands(id,digest,result) VALUES ($1,$2,'{}') ON CONFLICT DO NOTHING",
        &[&id, &digest],
    )? == 0
    {
        let row = tx.query_one(
            "SELECT digest,result FROM pilot.commands WHERE id=$1",
            &[&id],
        )?;
        ensure!(
            row.get::<_, String>(0) == digest,
            "Request ID reused with different input"
        );
        return Ok(Some(row.get(1)));
    }
    Ok(None)
}

pub(super) fn allow_sender(client: &mut Client, address: &str, request_id: Uuid) -> Result<Value> {
    let address = mail::mailbox(address).context("Choose one exact sender address")?;
    let digest = format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(&("allow-sender", &address))?)
    );
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    if let Some(result) = begin_command(&mut tx, request_id, &digest)? {
        return Ok(result);
    }
    let removed = tx.execute(
        "DELETE FROM pilot.ignored_senders WHERE address=$1",
        &[&address],
    )?;
    let result = json!({"removed":removed==1,"request_id":request_id});
    finish_command(&mut tx, request_id, &result)?;
    tx.commit()?;
    Ok(result)
}

pub(super) fn finish_command(tx: &mut Transaction, id: Uuid, result: &Value) -> Result<()> {
    tx.execute(
        "UPDATE pilot.commands SET result=$1 WHERE id=$2",
        &[&result, &id],
    )?;
    Ok(())
}

pub(super) fn status(client: &mut impl GenericClient, sync: Option<bool>) -> Result<Status> {
    let row = client.query_one(
        "SELECT
        (SELECT count(*) FROM pilot.outbox WHERE delivered_at IS NULL AND held IS NULL),
        (SELECT count(*) FROM pilot.outbox WHERE held IS NOT NULL)
            + (SELECT count(*) FROM pilot.issues WHERE remote_problem IS NOT NULL),
        (SELECT count(*) FROM pilot.updates),
        (SELECT to_char(last_sync,'YYYY-MM-DD HH24:MI:SS UTC') FROM pilot.provider),
        (SELECT problem FROM pilot.provider), (SELECT project_id FROM pilot.provider),
        (SELECT to_char(retry_after,'YYYY-MM-DD HH24:MI:SS UTC') FROM pilot.provider WHERE retry_after>now()),
        (SELECT to_char(min(i.created_at),'YYYY-MM-DD HH24:MI:SS UTC') FROM pilot.outbox o
         JOIN pilot.issues i ON o.issue_id=i.id WHERE o.delivered_at IS NULL AND o.held IS NULL)",
        &[],
    )?;
    Ok(Status {
        live: None,
        pending: row.get(0),
        held: row.get(1),
        updates: row.get(2),
        last_sync: row.get(3),
        problem: row.get(4),
        project: row.get(5),
        retry_after: row.get(6),
        oldest_pending: row.get(7),
        configured: sync.is_some(),
        automatic: sync.unwrap_or(false),
    })
}

pub(super) fn list(
    client: &mut Client,
    sync: Option<bool>,
    policies: &[Policy],
    search: Option<live::reader::Search>,
    drafts: bool,
) -> Result<Snapshot> {
    let mut tx = client
        .build_transaction()
        .isolation_level(IsolationLevel::RepeatableRead)
        .read_only(true)
        .start()?;
    let external = search.as_ref().is_some_and(|s| s.external);
    let page = search.map(|s| live::reader::page(&mut tx, s)).transpose()?;
    let ids = page.as_ref().map(|p| &p.ids);
    let documents = live::finance::DOCUMENT_SOURCES;
    // Resolve at read time too: older copies and deliveries that raced the
    // sender receipt must leave Triage without changing their IMAP flags.
    let rows = tx.query(
        &format!("SELECT m.headers,m.thread_id,
            CASE WHEN sent.id IS NOT NULL THEN 'sent-copy' ELSE m.route END AS route,
            m.contexts <@ m.reviewed_contexts,m.revision,
            CASE WHEN {AUTO_REPLY_LINK} THEN NULL ELSE i.number END,
            m.contexts,m.reviewed_contexts,m.message_note,coalesce(m.disposition='ignore',false),
            coalesce(s.archive_only,sl.archive_only,false) OR sent.id IS NOT NULL,
            (SELECT jsonb_object_agg(context,summary) FROM pilot.thread_summaries
             WHERE thread_id=m.thread_id AND context=ANY(m.contexts)),m.excluded_contexts,
            coalesce(s.similarity_score >= $2,false) AS similar_ignored,
            coalesce(s.similar_example,false) AS similar_example,
            coalesce(s.similar_example AND s.embedding IS NULL
                AND s.embedding_retry IS DISTINCT FROM 'infinity'::timestamptz,false) AS similarity_pending,
            sl.metadata AS slack,
            CASE WHEN octet_length(sl.posts::text)<=2048 THEN sl.posts END AS posts
        FROM pilot.readable_messages m JOIN pilot.threads t ON m.thread_id=t.id
        LEFT JOIN pilot.issues i ON m.issue_id=i.id
        LEFT JOIN pilot.sources s ON s.message_id=m.id
        LEFT JOIN pilot.account_messages a ON a.message_id=m.id
        LEFT JOIN ({SENT_MAIL}) sent ON sent.external_id=coalesce(s.external_id,a.external_id)
            AND sent.sender=s.sender
        LEFT JOIN pilot.slack_threads sl ON sl.message_id=m.id
        WHERE ($3 OR (sl.message_id IS NULL AND m.id NOT LIKE 'imap:%')) AND
            ($1::text[] IS NULL OR m.id=ANY($1) OR m.issue_id IS NOT NULL OR (SELECT name FROM pilot.contexts WHERE ledger='orders' AND NOT archived)=ANY(m.contexts)
             OR ($4 AND ('invoices'=ANY(m.contexts) OR m.id IN (SELECT d.id FROM ({documents}) d)))
             OR (sent.id IS NULL AND NOT coalesce(s.archive_only,sl.archive_only,true)
                 AND NOT (m.headers->>'seen')::boolean AND NOT m.contexts <@ m.reviewed_contexts))
        ORDER BY max(m.sent_at) OVER(PARTITION BY t.id) DESC, t.id, m.sent_at, m.id"),
        &[&ids, &live::similarity::THRESHOLD, &external, &live::finance::enabled(policies)],
    )?;
    // Keep small transcripts in the snapshot. Larger conversations and those
    // above the aggregate budget are fetched on selection at this revision.
    let mut inline_bytes: usize = 2 * 1024 * 1024;
    let mut messages = Vec::with_capacity(rows.len());
    for row in rows {
        let mut slack = row.get::<_, Option<Value>>("slack");
        if let Some(metadata) = &mut slack
            && let Some(posts) = row.get::<_, Option<Value>>("posts")
            && let Some(rest) = inline_bytes.checked_sub(serde_json::to_vec(&posts)?.len())
        {
            metadata["posts"] = posts;
            inline_bytes = rest;
        }
        let mut message = Message {
            mail: serde_json::from_value(row.get(0))?,
            slack: slack.map(serde_json::from_value).transpose()?,
            reply: None,
            thread: row.get::<_, Uuid>(1).to_string(),
            thread_summaries: row
                .get::<_, Option<Value>>(11)
                .map(serde_json::from_value)
                .transpose()?
                .unwrap_or_default(),
            route: row.get(2),
            reviewed: row.get(3),
            revision: row.get(4),
            issue: row.get::<_, Option<i64>>(5).map(|id| format!("PILOT-{id}")),
            contexts: row.get(6),
            excluded_contexts: row.get(12),
            reviewed_contexts: row.get(7),
            triage_contexts: Vec::new(),
            note: row.get(8),
            ignored: row.get(9),
            similar_ignored: row.get("similar_ignored"),
            similar_example: row.get("similar_example"),
            similarity_pending: row.get("similarity_pending"),
        };
        if !row.get::<_, bool>(10) {
            message.resolve_triage(policies);
        }
        messages.push(message);
    }
    if drafts && page.is_some() {
        live::drafts::project(&mut tx, &mut messages)?;
    }
    let mut todos = super::tasks::list(&mut tx)?;
    if page.is_some() {
        todos.retain(|t| policies.iter().any(|p| p.name == t.context));
    }
    let mut planning = super::agenda::list(&mut tx)?;
    planning.rank(&todos)?;
    let mut projects = super::tasks::projects(&mut tx)?;
    if page.is_some() {
        projects.retain(|t| policies.iter().any(|p| p.name == t.context));
    }
    let mut status = status(&mut tx, sync)?;
    if page.is_some() {
        live::health(&mut tx, &mut status, policies)?;
    }
    let mut ledger = if policies
        .iter()
        .any(|p| p.ledger.as_deref() == Some("orders"))
    {
        orders::list(&mut tx)?
    } else {
        Default::default()
    };
    if live::finance::enabled(policies) {
        ledger.documents = live::finance::list(&mut tx, &messages, &ledger.orders)?;
    }
    tx.commit()?;
    Ok(Snapshot {
        slack_preview: false,
        context_config: String::new(),
        slack_choices: Vec::new(),
        page,
        planning,
        ledger,
        policies: policies.to_vec(),
        messages,
        todos,
        projects,
        status,
    })
}

/// Refresh the local ledger when configured. The task preview leaves
/// instructions pending and never creates work.
pub(super) fn update(
    client: &mut Client,
    context: Option<&str>,
    update_orders: bool,
    live: bool,
) -> Result<Value> {
    ensure!(
        context.is_none() || self::context(client, context.unwrap())?,
        "Unknown context"
    );
    let mut tx = client
        .build_transaction()
        .isolation_level(IsolationLevel::RepeatableRead)
        .start()?;
    let results: Vec<_> = tx
        .query(
            "SELECT i.number,coalesce(nullif(i.summary,''), i.title),
            (SELECT count(*) FROM pilot.instructions WHERE issue_id=i.id AND consumed_at IS NULL)+i.note_pending::int
        FROM pilot.issues i WHERE NOT completed AND ($1::text IS NULL OR context=$1) ORDER BY number",
            &[&context],
        )?
        .iter()
        .map(|r| {
            json!({"issue":format!("PILOT-{}",r.get::<_,i64>(0)),"summary":r.get::<_,String>(1),
                "pending_notes":r.get::<_,i64>(2)})
        })
        .collect();
    let mut result = json!({"preview":!live,"open":results});
    if live {
        live::request(&mut tx, context)?;
        result["queued"] = json!(true);
    }
    if update_orders {
        orders::reconcile(&mut tx)?;
        let ledger = orders::list(&mut tx)?;
        if context.is_some() || !ledger.orders.is_empty() || !ledger.unresolved.is_empty() {
            let today = orders::today(&mut tx)?.to_string();
            let mut deliveries = Vec::new();
            for order in &ledger.orders {
                let mut due = order
                    .items
                    .iter()
                    .filter(|i| i.arrives_on(&today))
                    .peekable();
                if live {
                    for item in due {
                        deliveries.push(format!(
                            "{} · {} · {} · {}",
                            order.key,
                            order.merchant,
                            item.name,
                            item.destination()
                        ));
                    }
                } else if due.peek().is_some() {
                    deliveries.push(format!("{} · {}", order.key, order.merchant));
                }
            }
            result["ledger"] = json!({"orders":ledger.orders.len(), "unresolved":ledger.unmatched_count(),
                "deliveries_today":deliveries,
                "attention":ledger.orders.iter().filter(|order|!order.attention.is_empty()).map(|order|json!({"key":order.key,"reasons":order.attention})).collect::<Vec<_>>()});
        }
    }
    if !live {
        tx.execute("INSERT INTO pilot.updates(result) VALUES ($1)", &[&result])?;
    }
    tx.commit()?;
    Ok(result)
}
