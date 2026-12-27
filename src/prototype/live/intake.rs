//! Mail is captured once, even if the classifier is down. Resolve the
//! nearest unambiguous parent before making any classification request.
use super::super::{FINANCE, mail, policy::Processor};
use super::*;

mod email_me;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Capture {
    key: String,
    uid: i64,
    mail: Incoming,
    email_me: Option<email_me::Evidence>,
    parents: Vec<String>,
    contexts: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Analysis {
    id: String,
    revision: i64,
    summary: String,
    task_title: Option<String>,
    contexts: Vec<String>,
    #[serde(default)]
    facts: Option<Value>,
    #[serde(default)]
    documents: Option<Vec<finance::Evidence>>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Seen {
    uid: i64,
    seen: bool,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum FlagException {
    Duplicate,
    Missing,
}

pub(super) fn lock(client: &mut Client) -> Result<Transaction<'_>> {
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    Ok(tx)
}

// Deployments set both switches explicitly. The direct development harness
// exercises the original adapter protocol unless it opts into the new policy.
fn local_only() -> bool {
    std::env::var("MRASSISTANT_SEEN").as_deref() == Ok("local")
}

pub(super) fn check_options(tx: &mut Transaction) -> Result<()> {
    for (name, modes) in [
        ("MRASSISTANT_FILING", ["manual", "broker"]),
        ("MRASSISTANT_SEEN", ["local", "write"]),
    ] {
        if std::env::var_os(name).is_some() {
            ensure!(
                modes.contains(&std::env::var(name)?.as_str()),
                "Check the operator's mail policy"
            );
        }
    }
    if local_only() {
        // A later opt-in covers new decisions only. Preserve blocked or
        // ambiguous rows and fence any previous retry until explicit replay.
        tx.execute(
            "UPDATE pilot.flag_queue SET retry_at='infinity',failure='recovery_review'
             WHERE failure IS NULL OR failure='verification'",
            &[],
        )?;
    }
    if let Ok(expected) = std::env::var("MRASSISTANT_PRIMARY_BINDING") {
        ensure!(
            expected.len() == 64 && expected.bytes().all(|v| v.is_ascii_hexdigit()),
            "Invalid primary binding"
        );
        if let Some(row) =
            tx.query_opt("SELECT primary_binding,history_before FROM pilot.live", &[])?
        {
            ensure!(
                row.get::<_, Option<&str>>(0)
                    .map_or(row.get::<_, Option<i64>>(1).is_none(), |v| v == expected),
                "Reconcile the existing mailbox before activation"
            );
        }
    }
    Ok(())
}

pub(super) fn inventory(
    client: &mut Client,
    max_uid: i64,
    validity: i64,
    classify_from: &str,
    binding: Option<&str>,
) -> Result<Value> {
    ensure!(max_uid >= 0 && validity > 0, "Invalid IMAP checkpoint");
    let mut tx = lock(client)?;
    let row = tx.query_one(
        "SELECT history_before, uid_validity, classify_from IS NULL, imported_at IS NOT NULL
         FROM pilot.live FOR UPDATE",
        &[],
    )?;
    ensure!(
        row.get::<_, Option<i64>>(1)
            .is_none_or(|old| old == validity),
        "IMAP UIDVALIDITY changed"
    );
    let boundary = row.get::<_, Option<i64>>(0);
    let expected = std::env::var("MRASSISTANT_PRIMARY_BINDING").ok();
    ensure!(
        binding == expected.as_deref(),
        "Unexpected mailbox identity"
    );
    if let Some(binding) = binding {
        let v = tx.query_one(
            "SELECT primary_binding, classify_from::text FROM pilot.live",
            &[],
        )?;
        if let Some(saved) = v.get::<_, Option<&str>>(0) {
            ensure!(
                saved == binding
                    && boundary == Some(max_uid)
                    && v.get::<_, Option<&str>>(1) == Some(classify_from),
                "Reconcile the existing import boundary"
            );
        } else {
            ensure!(boundary.is_none(), "Unbound previous import");
            tx.execute("UPDATE pilot.live SET primary_binding=$1", &[&binding])?;
        }
    }
    if row.get::<_, bool>(2) {
        crate::poll::parse_date(classify_from)?;
        tx.execute(
            "UPDATE pilot.live SET history_before=coalesce(history_before,$1),
             uid_validity=$2, classify_from=$3::text::date",
            &[&max_uid, &validity, &classify_from],
        )?;
        if boundary.is_some() {
            // Version 8 used Berlin midnight. Correct only the overlap on
            // upgrade. Preserve reviewed, edited and manually linked mail.
            let changed = tx.execute(
                "UPDATE pilot.sources s SET archive_only=true
                 FROM pilot.messages m, pilot.live l
                 WHERE s.message_id=m.id AND s.historical AND NOT s.archive_only
                   AND NOT s.suppressed AND m.revision=1 AND m.disposition IS NULL
                   AND m.issue_id IS NULL AND NOT EXISTS (
                     SELECT 1 FROM pilot.order_evidence e WHERE e.message_id=m.id AND e.manual_keys IS NOT NULL)
                   AND m.sent_at>=extract(epoch FROM l.classify_from::timestamp AT TIME ZONE 'Europe/Berlin')
                   AND m.sent_at<extract(epoch FROM l.classify_from::timestamp AT TIME ZONE 'UTC')",
                &[],
            )?;
            if changed > 0 {
                tx.execute("UPDATE pilot.changes SET generation=generation+1", &[])?;
            }
        }
    }
    tx.commit()?;
    let keys = client
        .query(
            "SELECT local_key FROM pilot.sources WHERE uid IS NOT NULL",
            &[],
        )?
        .into_iter()
        .map(|r| r.get::<_, String>(0))
        .collect::<Vec<_>>();
    Ok(json!({"keys":keys,"boundary":boundary.unwrap_or(max_uid),"imported":row.get::<_,bool>(3)}))
}

fn known_contexts(policies: &[Policy], contexts: &[String]) -> Result<()> {
    ensure!(
        contexts
            .iter()
            .enumerate()
            .all(|(i, name)| policies.iter().any(|p| &p.name == name)
                && !contexts[..i].contains(name)),
        "Invalid context evidence"
    );
    Ok(())
}

fn fallback(policies: &[Policy]) -> &str {
    policies
        .iter()
        .find(|p| p.fallback)
        .expect("validated fallback")
        .name
        .as_str()
}

fn parent(tx: &mut Transaction, parents: &[String]) -> Result<Option<Uuid>> {
    if parents.is_empty() {
        return Ok(None);
    }
    // A delivered copy and its sent draft are one parent, even if a copy
    // was classified into a different thread before the receipt arrived.
    // An unrelated source reusing the Message-ID must still be ambiguous.
    let rows = tx.query(
        &format!(
            "WITH sent AS (SELECT * FROM ({}) d WHERE external_id=ANY($1))
        SELECT s.external_id,m.thread_id FROM pilot.sources s
        JOIN pilot.messages m ON m.id=s.message_id WHERE s.external_id=ANY($1)
        AND NOT s.suppressed AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
        AND NOT EXISTS (SELECT FROM sent d WHERE d.external_id=s.external_id AND d.sender=s.sender)
        UNION ALL
        SELECT d.external_id,coalesce(m.thread_id,d.id) FROM sent d
        LEFT JOIN pilot.messages m ON m.id=d.source
        WHERE coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')",
            db::SENT_MAIL
        ),
        &[&parents],
    )?;
    for id in parents {
        let mut matches = rows.iter().filter(|r| r.get::<_, &str>(0) == id);
        if let Some(row) = matches.next() {
            // A duplicated Message-ID is insufficient evidence for inheritance.
            if matches.next().is_some() {
                return Ok(None);
            }
            let thread: Uuid = row.get(1);
            // A new reply must not silently disappear into an archived context.
            // If membership is stale, classify it afresh and preserve the old thread.
            if tx.query_opt("SELECT 1 FROM pilot.threads t JOIN pilot.contexts c ON c.name=ANY(t.contexts) WHERE t.id=$1 AND c.archived LIMIT 1",&[&thread])?.is_none(){
                return Ok(Some(thread));
            }
            return Ok(None);
        }
    }
    Ok(None)
}

// Keep the real inbox delivery searchable. The sent draft already supplies
// the task's virtual reply, and its context is authoritative for this copy.
fn archive_sent_copy(
    tx: &mut Transaction,
    mail: &Incoming,
    external: Option<&str>,
    sender: Option<&str>,
    routed: bool,
) -> Result<bool> {
    let (Some(id), Some(sender)) = (external, sender) else {
        return Ok(false);
    };
    if !id.starts_with("reply.") {
        return Ok(false);
    }
    let Some(row) = tx.query_opt(
        &format!(
            "SELECT v.thread_id,v.context,d.source IS NOT NULL
            FROM ({}) d JOIN pilot.draft_scope v ON v.id=d.id
            JOIN pilot.contexts c ON c.name=v.context AND NOT c.archived
            WHERE d.external_id=$1 AND d.sender=$2",
            db::SENT_MAIL
        ),
        &[&id, &sender],
    )?
    else {
        return Ok(false);
    };
    if !routed {
        let thread: Uuid = row.get(0);
        let context: &str = row.get(1);
        let reply: bool = row.get(2);
        tx.execute(
            "INSERT INTO pilot.messages(id,fingerprint,thread_id,route,headers,sent_at,contexts,detached)
             VALUES($1,$2,$3,'thread',$4,$5,ARRAY[$6::text],$7)",
            &[&mail.id,&mail.fingerprint,&thread,&json!(mail),&mail.timestamp,&context,&reply],
        )?;
    }
    tx.execute(
        "UPDATE pilot.sources SET routed=true,archive_only=true,summarized=true,
            extracted=true,attempts=0,failure=NULL,analysis_attempt=NULL WHERE message_id=$1",
        &[&mail.id],
    )?;
    Ok(true)
}

fn route(
    tx: &mut Transaction,
    mail: &Incoming,
    ancestor: Option<Uuid>,
    tags: &[String],
    policies: &[Policy],
) -> Result<Vec<String>> {
    let context = db::insert_mail(tx, mail, ancestor, tags, fallback(policies))?;
    tx.execute(
        "UPDATE pilot.sources SET routed=true WHERE message_id=$1",
        &[&mail.id],
    )?;
    if let Some(thread) = ancestor {
        tx.execute(
            "DELETE FROM pilot.thread_summaries WHERE thread_id=$1 AND context=$2",
            &[&thread, &context],
        )?;
    }
    Ok(vec![context])
}

pub(super) fn capture(
    client: &mut Client,
    policies: &[Policy],
    rows: Vec<Capture>,
) -> Result<Value> {
    ensure!(rows.len() <= 500, "Too many sources");
    let mut tx = lock(client)?;
    let checkpoint = tx.query_one(
        "SELECT history_before, extract(epoch FROM classify_from::timestamp AT TIME ZONE 'UTC')::bigint
         FROM pilot.live WHERE history_before IS NOT NULL AND classify_from IS NOT NULL",
        &[],
    )?;
    let boundary: i64 = checkpoint.get(0);
    let cutoff: i64 = checkpoint.get(1);
    let default_context = fallback(policies);
    let manual = std::env::var("MRASSISTANT_FILING").as_deref() == Ok("manual");
    ensure!(
        !manual || default_context == "misc",
        "Manual filing requires the misc fallback"
    );
    let invoices = policies
        .iter()
        .find(|p| p.ledger.as_deref() == Some("invoices"));
    let mut captured = 0;
    let mut routed = 0;
    let mut suppressed = 0;
    for row in rows {
        let mut mail = row.mail;
        ensure!(
            !row.key.is_empty()
                && row.key.len() <= 255
                && !row.key.contains('/')
                && !row.key.chars().any(char::is_control)
                && !matches!(row.key.as_str(), "." | "..")
                && row.uid > 0
                && row.uid <= u32::MAX as i64
                && mail.fingerprint.len() == 64
                && mail.fingerprint.bytes().all(|b| b.is_ascii_hexdigit())
                && mail.id.len() <= 998
                && !mail.id.contains(['<', '>'])
                && !mail.id.chars().any(char::is_control)
                && row.parents.len() <= 64
                && !mail.invoice_pending
                && mail.invoice_files.is_empty()
                && mail.summary.is_empty(),
            "Invalid source"
        );
        known_contexts(policies, &row.contexts)?;
        if let Some(previous) = tx.query_opt(
            "SELECT fingerprint FROM pilot.sources WHERE local_key=$1",
            &[&row.key],
        )? {
            ensure!(
                previous.get::<_, &str>(0) == mail.fingerprint,
                "Mail source changed"
            );
            continue;
        }
        let external = (!mail.id.is_empty()).then(|| mail.id.clone());
        if external.is_none()
            || mail.id.starts_with("imap:")
            || mail.id.starts_with("slack:")
            || tx
                .query_opt(
                    "SELECT 1 FROM pilot.sources WHERE message_id=$1",
                    &[&mail.id],
                )?
                .is_some()
        {
            mail.id = format!("local-{}-{}@pilot.invalid", row.uid, mail.fingerprint);
        }
        let address = mail::mailbox(&mail.from);
        let ignore = tx
            .query_opt(
                "SELECT 1 FROM pilot.ignored_senders WHERE address=$1",
                &[&address],
            )?
            .is_some();
        let historical = row.uid <= boundary;
        let archive = historical && mail.timestamp < cutoff;
        let mut headers = if ignore { json!({}) } else { json!(mail) };
        if !ignore
            && !historical
            && row.parents.is_empty()
            && external.as_ref() == Some(&mail.id)
            && let Some(evidence) = row.email_me
        {
            email_me::capture(&mut tx, &mail, evidence, &mut headers)?;
        }
        tx.execute("INSERT INTO pilot.sources(local_key,message_id,external_id,fingerprint,uid,parents,historical,
             archive_only,headers,suppressed,sender) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
             &[&row.key,&mail.id,&external,&mail.fingerprint,&row.uid,&row.parents,&historical,&archive,
               &headers,&ignore,&address])?;
        captured += 1;
        if ignore {
            suppressed += 1;
            continue;
        }
        if archive_sent_copy(
            &mut tx,
            &mail,
            external.as_deref(),
            address.as_deref(),
            false,
        )? {
            routed += 1;
            continue;
        }
        let ancestor = parent(&mut tx, &row.parents)?;
        let mut tags = if historical { row.contexts } else { vec![] };
        if historical && ancestor.is_none() && (archive || mail.seen) {
            // Include the document on initial routing so the legacy register
            // can still recognize untouched mail by its original revision.
            if let Some(ledger) = invoices
                && !tags.contains(&ledger.name)
                && finance::subject_kind(&mail.subject).is_some()
                && (tags.is_empty()
                    || ledger.gdpr_strict
                        == policies
                            .iter()
                            .any(|p| p.gdpr_strict && tags.contains(&p.name)))
            {
                tags.push(ledger.name.clone());
            }
            if tags.is_empty() {
                tags.push(default_context.to_owned());
            } else if tags.len() > 1 && default_context == "misc" {
                tags.retain(|name| name != "misc");
            }
        }
        // Preserve the deterministic thread and archive rules. Only a
        // deliberate operator choice permits manual filing without a model.
        if manual && tags.is_empty() && ancestor.is_none() {
            tags.push(default_context.to_owned());
        }
        if ancestor.is_some() || !tags.is_empty() {
            route(&mut tx, &mail, ancestor, &tags, policies)?;
            routed += 1;
        }
    }
    if captured > 0 {
        // Even a suppressed arrival can make a previously unique identity
        // ambiguous. Block pending writes in the same commit as the capture.
        block_ambiguous_flags(&mut tx)?;
    }
    tx.commit()?;
    Ok(json!({"captured":captured,"routed":routed,"suppressed":suppressed}))
}

pub(super) fn order_processor(policies: &[Policy]) -> bool {
    policies.iter().any(|p| p.processor == Processor::Orders)
}

pub(super) fn next(
    client: &mut Client,
    policies: &[Policy],
    eligibility: &jobs::Eligibility,
) -> Result<Value> {
    let mut tx = lock(client)?;
    let process_orders = order_processor(policies);
    // A parent may have been classified since capture. Resolve inheritance
    // locally even when no classifier may see pre-context mail. Keep this
    // separate so blocked messages cannot fill the model queue's LIMIT.
    for row in tx.query(
        "SELECT s.headers,s.parents FROM pilot.sources s
         WHERE NOT s.routed AND NOT s.suppressed AND s.retry_at<=now()
           AND cardinality(s.parents)>0 AND EXISTS (
               SELECT 1 FROM pilot.sources p WHERE p.external_id=ANY(s.parents)
               AND p.routed AND NOT p.suppressed)
           AND NOT EXISTS (
               SELECT 1 FROM pilot.sources p WHERE p.external_id=ANY(s.parents)
               AND p.uid<s.uid AND NOT p.suppressed AND NOT p.routed)
         ORDER BY s.historical, CASE WHEN s.historical THEN -s.uid ELSE s.uid END
         LIMIT 96",
        &[],
    )? {
        if let Some(thread) = parent(&mut tx, &row.get::<_, Vec<String>>(1))? {
            let mail: Incoming = serde_json::from_value(row.get(0))?;
            route(&mut tx, &mail, Some(thread), &[], policies)?;
        }
    }
    let activities = |strict| {
        usage::ACTIVITIES
            .into_iter()
            .filter(|name| eligibility.allows(name, strict))
            .collect::<Vec<_>>()
    };
    let rows = tx.query(
        "SELECT s.headers,s.local_key,m.contexts,m.revision,w.extract_order,q.needs_strict,
            (s.attempts>0 OR s.failure='split') IS TRUE,s.parents,s.external_id,s.sender
        FROM pilot.mail_work($1) w JOIN pilot.sources s ON s.message_id=w.message_id
        LEFT JOIN pilot.messages m ON m.id=s.message_id
        CROSS JOIN LATERAL (SELECT NOT s.routed OR pilot.strict_contexts(m.contexts) AS needs_strict,
            CASE WHEN NOT s.routed THEN 'mail_classify'
                 WHEN w.extract_order THEN 'order_extract' ELSE 'mail_summary' END AS activity) q
        WHERE s.retry_at<=now() AND CASE WHEN q.needs_strict THEN q.activity=ANY($3::text[])
                                         ELSE q.activity=ANY($2::text[]) END
          AND (s.routed OR NOT EXISTS (
            SELECT 1 FROM pilot.sources p WHERE p.external_id=ANY(s.parents)
              AND p.uid<s.uid AND NOT p.suppressed AND NOT p.routed
        ))
        ORDER BY s.historical,s.routed, CASE WHEN s.historical THEN -s.uid ELSE s.uid END
        LIMIT 96",
        &[&process_orders,&activities(false),&activities(true)],
    )?;
    let mut work = vec![];
    let mut batch = None;
    for row in rows {
        let (mail, note) = email_me::source(&mut tx, row.get(0))?;
        let contexts = row.get::<_, Option<Vec<String>>>(2).unwrap_or_default();
        // The sender may have confirmed delivery since capture.
        if archive_sent_copy(&mut tx, &mail, row.get(8), row.get(9), !contexts.is_empty())? {
            continue;
        }
        // A newly routed ancestor or a parent outside the bounded pass
        // above still takes precedence over classification. Re-read the
        // inherited activity and eligibility on the next poll.
        if contexts.is_empty()
            && let Some(thread) = parent(&mut tx, &row.get::<_, Vec<String>>(7))?
        {
            route(&mut tx, &mail, Some(thread), &[], policies)?;
            continue;
        }
        let revision = row.get::<_, Option<i64>>(3).unwrap_or_default();
        let extract: bool = row.get(4);
        let strict: bool = row.get(5);
        let mode = (contexts.is_empty(), extract, strict, note.is_some());
        if *batch.get_or_insert(mode) != mode {
            continue;
        }
        // Retry an invalid batch one record at a time. A single bad
        // completion cannot exhaust all its neighbours' retry budgets.
        let retry = row.get::<_, bool>(6);
        if retry && !work.is_empty() {
            continue;
        }
        let mut job = json!({"id":mail.id,"key":row.get::<_,String>(1),"fingerprint":mail.fingerprint,
            "revision":revision,"contexts":contexts,"order":extract,"gdpr-strict":strict,
            "from":mail.from,"to":mail.to,"cc":mail.cc,"subject":mail.subject,"date":mail.date});
        if note.is_some() {
            ensure!(revision == 0, "Email Me already routed");
            job["email_me"] = json!(true);
            job["gdpr-strict"] = json!(true);
            let strict_contexts = tx.query(
                "SELECT name FROM pilot.contexts WHERE gdpr_strict AND NOT archived ORDER BY name",
                &[],
            )?;
            job["strict_contexts"] = json!(
                strict_contexts
                    .iter()
                    .map(|r| r.get::<_, String>(0))
                    .collect::<Vec<_>>()
            );
            work.push(job);
            break;
        }
        work.push(job);
        if retry || work.len() >= 8 {
            break;
        }
    }
    tx.commit()?;
    Ok(json!(work))
}

pub(super) fn analyze(
    client: &mut Client,
    policies: &[Policy],
    rows: Vec<Analysis>,
) -> Result<Value> {
    ensure!(rows.len() <= 8, "Too many model results");
    let mut tx = lock(client)?;
    let mut applied = 0;
    let mut reconcile = false;
    let invoices = finance::enabled(policies);
    let default_context = fallback(policies);
    for result in rows {
        known_contexts(policies, &result.contexts)?;
        let Some(row)=tx.query_opt("SELECT s.headers,s.parents,m.revision,m.contexts,s.summarized,s.extracted
            FROM pilot.sources s LEFT JOIN pilot.messages m ON m.id=s.message_id
            WHERE s.message_id=$1 AND NOT s.suppressed AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
            FOR UPDATE OF s",&[&result.id])? else {continue};
        if row.get::<_, Option<i64>>(2).unwrap_or_default() != result.revision {
            continue;
        }
        let summary = clean_summary(&result.summary)?;
        let (mail, note) = email_me::source(&mut tx, row.get(0))?;
        ensure!(
            note.is_some() == result.task_title.is_some(),
            "Unexpected task or changed Email Me settings"
        );
        if let (Some(note), Some(title)) = (note, result.task_title) {
            ensure!(
                result.revision == 0
                    && result.facts.is_none()
                    && result.documents.is_none()
                    && result.contexts.len() <= 1,
                "Invalid Email Me classification"
            );
            let context = result
                .contexts
                .first()
                .map_or(default_context, String::as_str);
            email_me::apply(
                &mut tx,
                policies,
                Incoming { summary, ..mail },
                context,
                note,
                &title,
            )?;
            applied += 1;
            continue;
        }
        let checked = invoices && result.documents.is_some();
        let documents = if invoices {
            finance::analyzed(&mail, result.documents, result.facts.as_ref())
        } else {
            Vec::new()
        };
        let contexts = if let Some(current) = row.get::<_, Option<Vec<String>>>(3) {
            current
        } else {
            let parent = parent(&mut tx, &row.get::<_, Vec<String>>(1))?;
            let mut tags = vec![];
            if parent.is_none() {
                tags = result.contexts;
                // A catch-all is not an additional match. Legacy custom
                // fallback contexts may have independent topical rules.
                if default_context == "misc" {
                    tags.retain(|name| name != default_context);
                }
                if invoices {
                    tags.retain(|name| name != FINANCE);
                    if !documents.is_empty() {
                        tags.push(FINANCE.into());
                    }
                }
                if tags.is_empty() {
                    tags.push(default_context.to_owned());
                }
            }
            route(&mut tx, &mail, parent, &tags, policies)?
        };
        let order = policies
            .iter()
            .any(|p| p.processor == Processor::Orders && contexts.contains(&p.name));
        if invoices {
            finance::record(&mut tx, &result.id, &documents, default_context == "misc")?;
        }
        if !row.get::<_, bool>(4) {
            tx.execute("UPDATE pilot.messages SET headers=jsonb_set(headers,'{summary}',to_jsonb($2::text))
                WHERE id=$1",&[&result.id,&summary])?;
            tx.execute("DELETE FROM pilot.thread_summaries WHERE thread_id=(SELECT thread_id FROM pilot.messages WHERE id=$1)", &[&result.id])?;
        }
        let mut extracted = false;
        if order
            && !row.get::<_, bool>(5)
            && let Some(facts) = result.facts
        {
            orders::analyzed(&mut tx, &result.id, facts)?;
            extracted = true;
            reconcile = true;
        }
        // An explicit negative is stronger than the import heuristics. For
        // orders wait until extraction has had its own chance to find a bill.
        if checked && documents.is_empty() && (!order || extracted) {
            tx.execute(
                "UPDATE pilot.messages SET finance_documents='[]' WHERE id=$1 AND finance_documents IS NULL",
                &[&result.id],
            )?;
        }
        tx.execute(
            "UPDATE pilot.sources SET headers=headers-'email_me',summarized=true,extracted=extracted OR $2,
            attempts=0,failure=NULL,analysis_attempt=NULL,retry_at=now() WHERE message_id=$1",
            &[&result.id, &extracted],
        )?;
        applied += 1;
    }
    if reconcile {
        orders::reconcile(&mut tx)?;
    }
    tx.commit()?;
    Ok(json!(applied))
}

pub(super) fn clean_summary(value: &str) -> Result<String> {
    let text = value.split_whitespace().collect::<Vec<_>>().join(" ");
    ensure!(
        !text.is_empty() && !text.chars().any(char::is_control),
        "Invalid summary"
    );
    Ok(text.chars().take(500).collect())
}

// Never discard an unsafe write. Its row also protects the local decision
// from an inbound Seen observation. Source identities are immutable after
// capture, so classify on startup, capture and enqueue, not every idle poll.
pub(super) fn block_ambiguous_flags(tx: &mut Transaction) -> Result<()> {
    tx.execute(
        "UPDATE pilot.flag_queue q
         SET failure=CASE WHEN nullif(s.external_id,'') IS NULL THEN 'missing' ELSE 'duplicate' END,
             retry_at='infinity'
         FROM pilot.sources s
         WHERE q.message_id=s.message_id AND s.uid IS NOT NULL
           AND (q.failure IS NULL OR q.failure='verification')
           AND (nullif(s.external_id,'') IS NULL OR EXISTS (
               SELECT FROM pilot.sources other WHERE other.external_id=s.external_id
               AND other.message_id<>s.message_id))",
        &[],
    )?;
    Ok(())
}

// Only after an explicit review or a successfully created opt-in task. For
// shared mail wait for the remaining human decisions before marking Seen.
pub(super) fn review(
    tx: &mut Transaction,
    review: &super::super::Review,
    policies: &[Policy],
) -> Result<()> {
    let (action, destination) = super::super::parse_line(&review.line)?;
    let id = &review.message_id;
    // An excluded suggestion is just a note. Preserve any pending Seen
    // decision and avoid restarting analysis for unchanged membership.
    if action == "add-context"
        && tx
            .query_one(
                "SELECT $2=ANY(excluded_contexts) FROM pilot.messages WHERE id=$1",
                &[id, &destination],
            )?
            .get::<_, bool>(0)
    {
        return Ok(());
    }
    if matches!(action, "ignore" | "ignore-sender") {
        if action == "ignore-sender" {
            tx.execute(
                "UPDATE pilot.sources SET suppressed=true,headers='{}',failure=NULL
                WHERE sender=(SELECT sender FROM pilot.sources WHERE message_id=$1)",
                &[id],
            )?;
        } else {
            tx.execute("UPDATE pilot.sources SET suppressed=true,headers='{}',failure=NULL WHERE message_id=$1",&[id])?;
        }
        tx.execute("DELETE FROM pilot.thread_summaries WHERE thread_id IN (SELECT m.thread_id FROM pilot.messages m
            JOIN pilot.sources s ON s.message_id=m.id WHERE s.suppressed)",&[])?;
        tx.execute("DELETE FROM pilot.flag_queue q USING pilot.sources s WHERE s.message_id=q.message_id AND s.suppressed",&[])?;
        return Ok(());
    }
    if matches!(action, "wrong-context" | "add-context") {
        if finance::enabled(policies) {
            if destination == Some(FINANCE) {
                finance::correct(tx, id, true)?;
            } else if action == "wrong-context"
                && review.context.as_deref().is_none_or(|name| name == FINANCE)
            {
                finance::correct(tx, id, false)?;
            }
        }
        tx.execute(
            "UPDATE pilot.account_messages SET manual=true WHERE message_id=$1",
            &[id],
        )?;
        tx.execute("DELETE FROM pilot.thread_summaries WHERE thread_id=(SELECT thread_id FROM pilot.messages WHERE id=$1)",&[id])?;
        tx.execute(
            "UPDATE pilot.sources SET archive_only=false,retry_at=now(),attempts=0,failure=NULL,analysis_attempt=NULL WHERE message_id=$1",
            &[id],
        )?;
    }
    if !matches!(
        action,
        "acknowledge"
            | "needs-reply"
            | "needs-action"
            | "assign-task"
            | "wrong-context"
            | "add-context"
    ) {
        return Ok(());
    }
    let row = tx.query_one(
        "SELECT contexts,reviewed_contexts,revision FROM pilot.messages WHERE id=$1",
        &[id],
    )?;
    let contexts: Vec<String> = row.get(0);
    let reviewed: Vec<String> = row.get(1);
    let seen = !matches!(action, "wrong-context" | "add-context")
        && !policies
            .iter()
            .any(|p| p.triage && contexts.contains(&p.name) && !reviewed.contains(&p.name));
    tx.execute("UPDATE pilot.messages SET headers=jsonb_set(headers,'{seen}',to_jsonb($2::boolean)) WHERE id=$1",&[id,&seen])?;
    if local_only() {
        tx.execute(
            "UPDATE pilot.sources SET local_seen=$2 WHERE message_id=$1 AND uid IS NOT NULL",
            &[id, &seen],
        )?;
        tx.execute("DELETE FROM pilot.flag_queue WHERE message_id=$1", &[id])?;
        return Ok(());
    }
    tx.execute(
        "UPDATE pilot.sources SET local_seen=NULL WHERE message_id=$1 AND local_seen IS NOT NULL",
        &[id],
    )?;
    // A later review replaces the desired flag but does not restore an
    // ambiguous identity, including one only the IMAP server could see.
    let queued = tx.execute(
        "INSERT INTO pilot.flag_queue AS q(message_id,revision,seen)
        SELECT $1,$2,$3 WHERE EXISTS (SELECT FROM pilot.sources WHERE message_id=$1 AND uid IS NOT NULL)
        ON CONFLICT(message_id) DO UPDATE SET revision=excluded.revision,seen=excluded.seen,
        attempts=CASE WHEN q.failure IN ('duplicate','missing') THEN q.attempts ELSE 0 END,
        failure=CASE WHEN q.failure IN ('duplicate','missing') THEN q.failure END,
        retry_at=CASE WHEN q.failure IN ('duplicate','missing') THEN 'infinity' ELSE now() END",
        &[id, &row.get::<_, i64>(2), &seen],
    )?;
    if queued > 0 {
        block_ambiguous_flags(tx)?;
    }
    Ok(())
}

pub(super) fn seen(client: &mut Client, rows: Vec<Seen>) -> Result<Value> {
    ensure!(rows.len() <= 50000, "Flag batch too large");
    let mut tx = lock(client)?;
    let rows = json!(
        rows.iter()
            .map(|r| json!({"uid":r.uid,"seen":r.seen}))
            .collect::<Vec<_>>()
    );
    let changed=tx.execute("WITH observed AS (SELECT * FROM jsonb_to_recordset($1::jsonb) AS f(uid bigint,seen bool)),
        updated AS (UPDATE pilot.sources s SET headers=jsonb_set(headers,'{seen}',to_jsonb(f.seen))
            FROM observed f WHERE s.uid=f.uid AND NOT s.suppressed AND s.local_seen IS NULL
              AND (s.headers->>'seen')::boolean IS DISTINCT FROM f.seen
              AND NOT EXISTS (SELECT 1 FROM pilot.flag_queue q WHERE q.message_id=s.message_id)
            RETURNING s.message_id,s.headers->'seen' AS flag)
        UPDATE pilot.messages m SET headers=jsonb_set(m.headers,'{seen}',u.flag),revision=m.revision+1,
            reviewed_contexts=CASE WHEN u.flag='false'::jsonb AND m.issue_id IS NULL AND m.disposition='acknowledge'
                THEN '{}'::text[] ELSE m.reviewed_contexts END
        FROM updated u WHERE m.id=u.message_id AND (m.headers->'seen') IS DISTINCT FROM u.flag",&[&rows])?;
    tx.commit()?;
    Ok(json!(changed))
}

pub(super) fn flags(client: &mut Client) -> Result<Value> {
    if local_only() {
        return Ok(json!([]));
    }
    // Keep the worker's existing uniqueness contract. The query proves it
    // again at dispatch, even if a source changed outside normal capture.
    let rows = client.query(
        "SELECT q.message_id,q.revision,q.seen,s.external_id,s.uid,s.local_key,s.fingerprint
        FROM pilot.flag_queue q JOIN pilot.sources s ON s.message_id=q.message_id
        WHERE s.uid IS NOT NULL AND NOT s.suppressed AND q.retry_at<=now()
          AND (q.failure IS NULL OR q.failure='verification')
          AND nullif(s.external_id,'') IS NOT NULL AND NOT EXISTS (
              SELECT FROM pilot.sources other WHERE other.external_id=s.external_id
              AND other.message_id<>s.message_id)
        ORDER BY q.retry_at LIMIT 20",
        &[],
    )?;
    Ok(json!(rows.iter().map(|r|json!({"id":r.get::<_,String>(0),"revision":r.get::<_,i64>(1),"seen":r.get::<_,bool>(2),
        "external":r.get::<_,String>(3),"uid":r.get::<_,i64>(4),"key":r.get::<_,String>(5),
        "fingerprint":r.get::<_,String>(6),"unique":true})).collect::<Vec<_>>()))
}

pub(super) fn flag_result(
    client: &mut Client,
    id: &str,
    revision: i64,
    verified: bool,
    exception: Option<FlagException>,
) -> Result<Value> {
    ensure!(
        !verified || exception.is_none(),
        "Verified flag result cannot be an exception"
    );
    let mut tx = lock(client)?;
    // A new review can supersede an in-flight write. Capture can also block
    // the same revision, so stale results must check both conditions.
    if verified {
        tx.execute("WITH applied AS (DELETE FROM pilot.flag_queue WHERE message_id=$1 AND revision=$2
            AND (failure IS NULL OR failure='verification') AND retry_at<=now()
            RETURNING seen) UPDATE pilot.sources SET headers=jsonb_set(headers,'{seen}',to_jsonb(applied.seen))
            FROM applied WHERE message_id=$1",&[&id,&revision])?;
    } else {
        let failure = match exception {
            Some(FlagException::Duplicate) => "duplicate",
            Some(FlagException::Missing) => "missing",
            None => "verification",
        };
        tx.execute(
            "UPDATE pilot.flag_queue SET attempts=attempts+1,failure=$3,
             retry_at=CASE WHEN $3='verification'
               THEN now()+least(60,1<<least(attempts,6))*interval '1 minute'
               ELSE 'infinity' END
             WHERE message_id=$1 AND revision=$2
               AND (failure IS NULL OR failure='verification') AND retry_at<=now()",
            &[&id, &revision, &failure],
        )?;
    }
    tx.commit()?;
    Ok(json!(true))
}
