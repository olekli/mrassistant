//! Only the mailbox worker sees candidates outside the session's context.
//! Never change an IMAP flag, a task link, or the route for future replies.
use super::*;
use serde::Serialize;

#[derive(Deserialize)]
#[serde(deny_unknown_fields, rename_all = "snake_case")]
#[allow(
    clippy::enum_variant_names,
    reason = "Variant names serialize to the public tool protocol"
)]
enum Tool {
    MailBackfill { since: String },
    MailBackfillStatus {},
    MailBackfillCancel {},
}

#[derive(Serialize, Deserialize)]
struct Job {
    id: Uuid,
    since: String,
    before: String,
    start: i64,
    end: i64,
    description_hash: String,
    status: String,
    checked: usize,
    added: usize,
    failed: usize,
    expires: i64,
    batch: Vec<Lease>,
}

#[derive(Serialize, Deserialize)]
struct Lease {
    lease: Uuid,
    id: String,
    revision: i64,
    attempt: Option<Uuid>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Decision {
    lease: Uuid,
    id: String,
    matched: Option<bool>,
    #[serde(default)]
    deferred: bool,
}

fn description(tx: &mut Transaction, context: &str) -> Result<Option<String>> {
    Ok(tx
        .query_one(
            "SELECT context_settings->'contexts'->$1::text->>'description' FROM pilot.live",
            &[&context],
        )?
        .get(0))
}

fn save(tx: &mut Transaction, context: &str, job: &Job) -> Result<()> {
    tx.execute(
        "UPDATE pilot.live SET archive_requests=jsonb_set(archive_requests,ARRAY[$1::text],$2)",
        &[&context, &json!(job)],
    )?;
    Ok(())
}

fn load(tx: &mut Transaction, context: &str) -> Result<Option<Job>> {
    let v: Option<Value> = tx
        .query_one(
            "SELECT archive_requests->$1::text FROM pilot.live",
            &[&context],
        )?
        .get(0);
    Ok(v.map(serde_json::from_value).transpose()?)
}

// Match mail_search. Never reveal identifiers or content from other contexts.
fn bounds(tx: &mut Transaction, context: &str, zone: &str) -> Result<Value> {
    Ok(tx
        .query_one(
            "SELECT jsonb_build_object('messages',count(*),'timezone',$2::text,
            'oldest',(to_timestamp(min(m.sent_at)) AT TIME ZONE $2)::date,
            'newest',(to_timestamp(max(m.sent_at)) AT TIME ZONE $2)::date)
         FROM pilot.messages m JOIN pilot.sources s ON s.message_id=m.id
         WHERE $1=ANY(m.contexts) AND s.uid IS NOT NULL AND NOT s.suppressed
         AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')",
            &[&context, &zone],
        )?
        .get(0))
}

pub(in super::super) fn session(
    client: &mut Client,
    context: &str,
    action: &str,
    args: Value,
    guard: Option<super::super::sessions::Guard>,
) -> Result<Value> {
    let tool: Tool = serde_json::from_value(json!({(action):args}))?;
    let mut tx = intake::lock(client)?;
    if let Some(guard) = guard {
        guard.check(&mut tx)?;
    }
    ensure!(db::context(&mut tx, context)?, "Context is archived");
    let mut current = load(&mut tx, context)?;
    let zone = super::super::agenda::timezone();
    let mut result = bounds(&mut tx, context, &zone)?;
    match tool {
        Tool::MailBackfill { since } => {
            let from = crate::poll::parse_date(&since)?;
            ensure!(since.as_str() >= "0001-01-01", "Invalid start date");
            let desc = description(&mut tx, context)?.context("Missing context description")?;
            let hash = digest(&desc)?;
            if let Some(job) = current.as_ref().filter(|j| j.status == "running") {
                ensure!(
                    since == job.since && hash == job.description_hash,
                    "Already running. Check status or cancel before changing the date."
                );
            } else {
                // A partial match before cancellation must not narrow the next request.
                let oldest = result["oldest"].as_str();
                let prior = current.as_ref().map(|j| j.before.as_str());
                let row = tx.query_one(
                    "SELECT least(coalesce($1::text::date,$2::text::date,classify_from),classify_from)::text,
                        extract(epoch FROM ($3::text::date::timestamp AT TIME ZONE $4))::bigint
                     FROM pilot.live WHERE imported_at IS NOT NULL AND classify_from IS NOT NULL",
                    &[&prior,&oldest,&since,&zone],
                ).context("Wait for the initial mail import")?;
                let before: String = row.get(0);
                ensure!(
                    from < crate::poll::parse_date(&before)?,
                    "Choose a date earlier than {before}"
                );
                let end = tx.query_one(
                    "SELECT extract(epoch FROM ($1::text::date::timestamp AT TIME ZONE $2))::bigint",
                    &[&before,&zone],
                )?.get(0);
                let mut job = Job {
                    id: Uuid::new_v4(),
                    since,
                    before,
                    start: row.get(1),
                    end,
                    description_hash: hash,
                    status: "running".into(),
                    checked: 0,
                    added: 0,
                    failed: 0,
                    expires: 0,
                    batch: vec![],
                };
                if candidates(&mut tx, context, &job, None, 1)?.is_empty() {
                    job.status = "completed".into();
                    // A client retry after the last batch should still report
                    // what the completed request did.
                    if let Some(previous) = current.take().filter(|previous| {
                        previous.status == "completed"
                            && previous.failed == 0
                            && previous.since == job.since
                            && previous.description_hash == job.description_hash
                    }) {
                        job = previous;
                    }
                }
                save(&mut tx, context, &job)?;
                current = Some(job);
            }
        }
        Tool::MailBackfillCancel {} => {
            if let Some(job) = current.as_mut().filter(|j| j.status == "running") {
                job.status = "cancelled".into();
                job.batch.clear();
                save(&mut tx, context, job)?;
            }
        }
        Tool::MailBackfillStatus {} => {}
    }
    result["backfill"] = if let Some(j) = current {
        let mut info = json!({"status":j.status, "since":j.since,"before":j.before, "checked":j.checked,
               "added":j.added, "failed":j.failed});
        if j.status == "running" {
            let ready: bool = tx.query_one(
                "SELECT coalesce(inference_mode='broker' AND inference_checked > now()-interval '1 minute'
                  AND NOT (inference_blocked ? 'mail_classify'), false) FROM pilot.live", &[],
            )?.get(0);
            if !ready {
                info["status"] = json!("waiting_for_classifier");
                info["reason"] = json!("Waiting for a GDPR-strict background mail classifier");
            }
        } else if j.status == "completed" && j.failed > 0 {
            info["status"] = json!("completed_with_errors");
        }
        info
    } else {
        json!({"status":"idle"})
    };
    tx.commit()?;
    Ok(result)
}

fn candidates(
    tx: &mut Transaction,
    context: &str,
    job: &Job,
    id: Option<&str>,
    limit: i64,
) -> Result<Vec<postgres::Row>> {
    // Checking a single ID at dispatch/commit uses exactly the same policy
    // as leasing the next page. Manual routing takes mail out of archive_only.
    Ok(tx.query(
        "SELECT m.id,m.revision,s.local_key,s.fingerprint,m.headers
         FROM pilot.messages m JOIN pilot.sources s ON s.message_id=m.id
         JOIN pilot.contexts c ON c.name=$1 AND NOT c.archived
         WHERE m.sent_at >= $2 AND m.sent_at < $3 AND ($4::text IS NULL OR m.id=$4)
           AND s.historical AND s.archive_only AND s.routed AND s.uid IS NOT NULL
           AND NOT s.suppressed AND NOT s.similar_example AND NOT m.detached
           AND m.disposition IS NULL AND m.issue_id IS NULL AND m.message_note IS NULL
           AND NOT $1=ANY(m.contexts) AND NOT $1=ANY(m.excluded_contexts)
           AND (c.gdpr_strict OR NOT pilot.strict_contexts(m.contexts))
           AND NOT EXISTS (SELECT FROM pilot.drafts d WHERE d.source=m.id AND d.state<>'discarded')
           AND NOT EXISTS (SELECT FROM pilot.ignored_senders i WHERE i.address=s.sender)
           AND coalesce(s.archive_checks->>$1,'') NOT IN ($5,$6)
         ORDER BY m.sent_at DESC,m.id LIMIT $7",
        &[
            &context,
            &job.start,
            &job.end,
            &id,
            &job.description_hash,
            &job.id.to_string(),
            &limit,
        ],
    )?)
}

fn active(tx: &mut Transaction) -> Result<Vec<(String, Job)>> {
    tx.query(
        "SELECT key,value FROM pilot.live,jsonb_each(archive_requests)
         WHERE value->>'status'='running' ORDER BY (value->>'expires')::bigint,key",
        &[],
    )?
    .into_iter()
    .map(|r| Ok((r.get(0), serde_json::from_value(r.get(1))?)))
    .collect()
}

fn valid(tx: &mut Transaction, context: &str, job: &Job) -> Result<Option<String>> {
    if db::context(tx, context)?
        && let Some(text) = description(tx, context)?
        && digest(&text)? == job.description_hash
    {
        return Ok(Some(text));
    }
    Ok(None)
}

fn now(tx: &mut Transaction) -> Result<i64> {
    Ok(tx
        .query_one("SELECT extract(epoch FROM now())::bigint", &[])?
        .get(0))
}

fn remember(tx: &mut Transaction, context: &str, id: &str, token: &str) -> Result<()> {
    tx.execute("UPDATE pilot.sources SET archive_checks=jsonb_set(archive_checks,ARRAY[$1::text],to_jsonb($2::text))
        WHERE message_id=$3", &[&context,&token,&id])?;
    Ok(())
}

pub(super) fn next(client: &mut Client, limit: u32) -> Result<Value> {
    ensure!((1..=8).contains(&limit), "Invalid archive batch");
    let mut tx = intake::lock(client)?;
    let now = now(&mut tx)?;
    for (context, mut job) in active(&mut tx)? {
        let Some(desc) = valid(&mut tx, &context, &job)? else {
            job.status = "cancelled".into();
            job.batch.clear();
            save(&mut tx, &context, &job)?;
            continue;
        };
        if !job.batch.is_empty() && job.expires > now {
            continue;
        }
        // An expired paid request may already have reached the provider.
        // Leave ambiguous rows for an explicit retry, never a paid loop.
        for item in job.batch.drain(..) {
            if item.attempt.is_some() {
                remember(&mut tx, &context, &item.id, &job.id.to_string())?;
                job.failed += 1;
            }
        }
        let mut rows = vec![];
        for row in candidates(&mut tx, &context, &job, None, i64::from(limit))? {
            let item = Lease {
                lease: Uuid::new_v4(),
                id: row.get(0),
                revision: row.get(1),
                attempt: None,
            };
            let headers: Value = row.get(4);
            rows.push(json!({"id":item.id,"revision":item.revision,"lease":item.lease,
                "key":row.get::<_,String>(2),"fingerprint":row.get::<_,String>(3),
                "from":headers["from"], "to":headers["to"],"cc":headers["cc"],"subject":headers["subject"],
                "gdpr-strict":true}));
            job.batch.push(item);
        }
        if rows.is_empty() {
            job.status = "completed".into();
            save(&mut tx, &context, &job)?;
            continue;
        }
        job.expires = now + 300;
        save(&mut tx, &context, &job)?;
        tx.commit()?;
        return Ok(json!({"context":context,"description":desc,"rows":rows}));
    }
    tx.commit()?;
    Ok(Value::Null)
}

fn unchanged(tx: &mut Transaction, context: &str, job: &Job, item: &Lease) -> Result<bool> {
    Ok(candidates(tx, context, job, Some(&item.id), 1)?
        .first()
        .is_some_and(|row| row.get::<_, i64>(1) == item.revision))
}

// Ordinary mail classification has no digest. A backfill target uses its
// random lease as the digest, with a separate binding from live mail jobs.
pub(super) fn bind(
    tx: &mut Transaction,
    attempt: Uuid,
    context: &str,
    id: &str,
    revision: Option<i64>,
    lease: &str,
    repeat: bool,
) -> Result<()> {
    let mut job = load(tx, context)?.context("No archive request")?;
    ensure!(
        job.status == "running" && job.expires > now(tx)? && valid(tx, context, &job)?.is_some(),
        "Inactive archive request"
    );
    let lease = Uuid::parse_str(lease)?;
    let pos = job
        .batch
        .iter()
        .position(|v| v.lease == lease && v.id == id && Some(v.revision) == revision)
        .context("Unknown archive item")?;
    let item = &job.batch[pos];
    ensure!(
        item.attempt == repeat.then_some(attempt) && unchanged(tx, context, &job, item)?,
        "Stale archive item"
    );
    if !repeat {
        job.batch[pos].attempt = Some(attempt);
        save(tx, context, &job)?;
    }
    Ok(())
}

pub(super) fn finish(client: &mut Client, rows: Vec<Decision>) -> Result<Value> {
    ensure!((1..=8).contains(&rows.len()), "Invalid archive results");
    let mut tx = intake::lock(client)?;
    let Some((context, mut job)) = active(&mut tx)?
        .into_iter()
        .find(|(_, j)| j.batch.iter().any(|v| v.lease == rows[0].lease))
    else {
        return Ok(json!(0));
    };
    if job.expires <= now(&mut tx)? || valid(&mut tx, &context, &job)?.is_none() {
        return Ok(json!(0));
    }
    ensure!(rows.len() == job.batch.len(), "Incomplete archive results");
    let mut added = 0;
    for (row, item) in rows.iter().zip(&job.batch) {
        ensure!(
            item.id == row.id && item.lease == row.lease,
            "Mismatched archive result"
        );
        if row.deferred {
            // A smaller broker payload can leave an unsent suffix. Only
            // requeue items for which there was no paid attempt.
            ensure!(
                item.attempt.is_none() && row.matched.is_none(),
                "Invalid deferred archive item"
            );
            continue;
        }
        if !unchanged(&mut tx, &context, &job, item)? {
            continue;
        }
        if let Some(matches) = row.matched {
            if matches {
                // Message-level membership only. The existing strict membership
                // trigger resolves mixed policies and records excluded labels.
                let thread: Uuid = tx
                    .query_one(
                        "UPDATE pilot.messages SET contexts=array_append(contexts,$1),
                    revision=revision+1 WHERE id=$2 AND revision=$3 RETURNING thread_id",
                        &[&context, &item.id, &item.revision],
                    )?
                    .get(0);
                tx.execute(
                    "DELETE FROM pilot.thread_summaries WHERE thread_id=$1
                     AND (context=$2 OR context=ANY(
                         SELECT unnest(excluded_contexts) FROM pilot.messages WHERE id=$3))",
                    &[&thread, &context, &item.id],
                )?;
                added += 1;
            } else {
                remember(&mut tx, &context, &item.id, &job.description_hash)?;
            }
            job.checked += 1;
        } else {
            // A new explicit request can retry this row. It is not a nonmatch.
            remember(&mut tx, &context, &item.id, &job.id.to_string())?;
            job.failed += 1;
        }
    }
    job.added += added;
    job.batch.clear();
    if candidates(&mut tx, &context, &job, None, 1)?.is_empty() {
        job.status = "completed".into();
    }
    save(&mut tx, &context, &job)?;
    tx.commit()?;
    Ok(json!(added))
}
