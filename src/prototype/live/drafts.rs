//! Three independent authorities: the model worker can propose text, the
//! reader can authorize a reviewed revision, and only the sender can claim it.
use super::super::{DraftChoice, DraftEdit, Message, Reply, mail};
use super::*;
use std::collections::HashMap;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Generated {
    to: String,
    subject: String,
    parent: Option<String>,
    references: Vec<String>,
    identities: Vec<String>,
    body: String,
}

fn address(text: &str) -> bool {
    !text.starts_with('-')
        && text.len() <= 254
        && text.find('@').is_some_and(|n| n <= 64)
        && mail::mailbox(text).as_deref() == Some(text)
}

// Keep the local part as reviewed and normalize the domain.
pub(super) fn bare_address(value: &str) -> Option<String> {
    let (local, domain) = value.split_once('@')?;
    let normalized = format!("{local}@{}", domain.to_ascii_lowercase());
    (address(&normalized) && domain.split('.').all(|label| label.len() <= 63)).then_some(normalized)
}

// A reply can inherit a single exact To/Cc match. An unaddressed or
// ambiguous message needs a user-selected default, even with one account.
fn resolve_sender<'a>(
    accounts: &'a [String],
    default: Option<&str>,
    identities: &[String],
) -> Option<&'a str> {
    let mut matched = accounts.iter().filter(|a| identities.contains(a));
    if let Some(address) = matched.next()
        && matched.next().is_none()
    {
        return Some(address);
    }
    let default = default?;
    accounts
        .iter()
        .find(|a| a.as_str() == default)
        .map(String::as_str)
}

fn sender_for(
    client: &mut impl GenericClient,
    context: &str,
    identities: &[String],
) -> Result<Option<String>> {
    let row = client.query_one(
        "SELECT reply_senders,context_settings->'contexts'->($1::text)->>'default_sender'
         FROM pilot.live",
        &[&context],
    )?;
    let accounts: Vec<String> = row.get(0);
    Ok(resolve_sender(&accounts, row.get(1), identities).map(str::to_owned))
}

fn normalize_cc(to: &str, mut copies: Vec<String>) -> Result<Vec<String>> {
    ensure!(copies.len() <= 20, "Provide at most 20 CC addresses");
    for i in 0..copies.len() {
        let normalized = bare_address(&copies[i]).context("Use bare email addresses for CC")?;
        ensure!(
            !to.eq_ignore_ascii_case(&normalized)
                && !copies[..i]
                    .iter()
                    .any(|other| other.eq_ignore_ascii_case(&normalized)),
            "Duplicate recipient in To or CC"
        );
        copies[i] = normalized;
    }
    Ok(copies)
}

fn printable(c: char) -> bool {
    !c.is_control()
        && !matches!(c, '\u{061c}' | '\u{200b}'..='\u{200f}' |
        '\u{2028}'..='\u{202e}' | '\u{2060}'..='\u{206f}' | '\u{feff}')
}

fn body_valid(value: &str) -> bool {
    !value.trim().is_empty()
        && value.len() <= 32768
        && value
            .chars()
            .all(|c| matches!(c, '\n' | '\t') || printable(c))
}

impl Generated {
    fn valid(&self) -> bool {
        let header_id = |s: &String| {
            s.len() <= 254 && !s.contains(['<', '>']) && mail::mailbox(s).is_some() && s.trim() == s
        };
        address(&self.to)
            && !self.subject.is_empty()
            && self.subject.chars().count() <= 2000
            && self.subject.chars().all(printable)
            && self.parent.as_ref().is_none_or(header_id)
            && self
                .parent
                .as_ref()
                .is_none_or(|id| self.references.last() == Some(id))
            && self.references.len() <= 20
            && self.references.iter().all(header_id)
            && self.identities.len() <= 100
            && self.identities.iter().all(|s| address(s))
            && body_valid(&self.body)
    }
}

// Lease generation (which has no external side effects), never SMTP. A late
// result cannot revive a discarded draft or overwrite a newer revision.
pub(super) fn next(
    client: &mut Client,
    live: &Live,
    eligibility: &jobs::Eligibility,
) -> Result<Value> {
    if !eligibility.allows("reply_draft", false) {
        return Ok(Value::Null);
    }
    let row = client.query_opt(
        "WITH job AS (
            SELECT d.id,m.id AS source,s.local_key,s.fingerprint,m.message_note AS note,i.context,p.needs_strict
            FROM pilot.drafts d
            JOIN pilot.messages m ON m.id=d.source
            JOIN pilot.issues i ON i.id=m.issue_id
            JOIN pilot.sources s ON s.message_id=m.id
            CROSS JOIN LATERAL (SELECT pilot.strict_contexts(m.contexts || ARRAY[i.context]) AS needs_strict) p
            WHERE d.state='pending' AND d.generation_attempt IS NULL AND d.retry_at<=now() AND (d.lease_until IS NULL OR d.lease_until<now())
              AND NOT s.suppressed AND m.issue_id IS NOT NULL AND m.message_note IS NOT NULL
              AND ($1 OR NOT p.needs_strict)
            ORDER BY d.created_at LIMIT 1 FOR UPDATE OF d SKIP LOCKED)
        UPDATE pilot.drafts d SET lease_until=now()+interval '5 minutes',revision=revision+1
        FROM job WHERE d.id=job.id RETURNING d.id,d.revision,jsonb_build_object('id',d.id,'revision',d.revision,
            'source',job.source,'key',job.local_key,'fingerprint',job.fingerprint,'note',job.note,'context',job.context,
            'gdpr-strict',job.needs_strict)",
        &[&eligibility.allows("reply_draft", true)],
    )?;
    let Some(row) = row else {
        return Ok(Value::Null);
    };
    let id: Uuid = row.get(0);
    let revision: i64 = row.get(1);
    let mut job: Value = row.get(2);
    // Invalid envelopes go through the normal failed-draft path. The worker
    // must not generate from a missing or mismatched context.
    let context = job["context"].as_str().context("Missing draft context")?;
    let source = job["source"].as_str().context("Missing draft source")?;
    job["reply_context"] =
        contact::for_reply(client, live, context, source, contact::Identity::Automatic)
            .unwrap_or(Value::Null);
    // Pin the identity used to gather greeting and signature examples. Never
    // take a From address from the model or change it when its answer arrives.
    let sender = job["reply_context"]["sender"].as_str();
    if client.execute(
        "UPDATE pilot.drafts SET sender=$3 WHERE id=$1 AND revision=$2 AND state='pending'",
        &[&id, &revision, &sender],
    )? == 0
    {
        return Ok(Value::Null);
    }
    Ok(job)
}

pub(super) fn generated(
    client: &mut Client,
    id: Uuid,
    revision: i64,
    result: Option<Generated>,
    retry_seconds: Option<i32>,
) -> Result<Value> {
    let affected = if let Some(seconds) = retry_seconds {
        ensure!(
            result.is_none() && (1..=86400).contains(&seconds),
            "Invalid retry"
        );
        client.execute(
            "UPDATE pilot.drafts SET revision=revision+1,lease_until=NULL,
                retry_at=now()+$3::integer*interval '1 second',problem='Generation delayed. Will retry.'
             WHERE id=$1 AND revision=$2 AND state='pending' AND lease_until>now()",
            &[&id,&revision,&seconds])?
    } else if let Some(r) = result.filter(Generated::valid) {
        client.execute(
            "UPDATE pilot.drafts SET state='ready',revision=revision+1,changed_at=now(),
                lease_until=NULL,recipient=$3,subject=$4,body=$5,parent=$6,refs=$7,identities=$8,
                sender=CASE WHEN sender=ANY(l.reply_senders) THEN sender END,problem=NULL
            FROM pilot.live l WHERE id=$1 AND revision=$2 AND state='pending' AND lease_until>now()",
            &[&id,&revision,&r.to,&r.subject,&r.body,&r.parent,&r.references,&r.identities])?
    } else {
        client.execute(
            "UPDATE pilot.drafts SET state='failed',revision=revision+1,changed_at=now(),lease_until=NULL,
                problem='Could not prepare a safe reply. Check the original or retry.'
             WHERE id=$1 AND revision=$2 AND state='pending' AND lease_until>now()",
            &[&id,&revision])?
    };
    Ok(json!(affected == 1))
}

pub(in super::super) mod contact;
pub(in super::super) mod notes;
mod session;
pub(in super::super) use session::session;

const PROJECTION: &str =
    "SELECT v.id,v.context,v.thread_id,v.task_key,v.subject,v.requested,d.created_at,
        d.source,d.state,d.revision,d.sender,d.recipient,d.cc,d.body,d.problem,l.reply_senders,
        d.task_id IS NOT NULL AS explicit_task,
        CASE WHEN d.state='ready' THEN l.context_settings->'always_bcc'->>d.sender
             ELSE d.bcc END AS bcc,
        extract(epoch from d.changed_at)::bigint AS timestamp
    FROM pilot.draft_scope v JOIN pilot.drafts d ON v.id=d.id CROSS JOIN pilot.live l";

// Apply the same de-duplication when displaying and authorizing the envelope.
// An explicit To or CC stays visible and should receive only one copy.
fn blind_copy(row: &postgres::Row) -> Option<String> {
    row.get::<_, Option<String>>("bcc").filter(|bcc| {
        !row.get::<_, Option<&str>>("recipient")
            .is_some_and(|to| to.eq_ignore_ascii_case(bcc))
            && !row
                .get::<_, Vec<&str>>("cc")
                .iter()
                .any(|cc| cc.eq_ignore_ascii_case(bcc))
    })
}

fn message(row: postgres::Row) -> Message {
    let id: Uuid = row.get("id");
    let revision: i64 = row.get("revision");
    let timestamp: i64 = row.get("timestamp");
    let state: String = row.get("state");
    let requested: bool = row.get("requested");
    let context: String = row.get("context");
    let source = row.get::<_, Option<String>>("source").unwrap_or_default();
    let summary = match state.as_str() {
        "pending" => "Preparing draft",
        "failed" => "Draft failed",
        "ready" if requested => "Review requested · not sent",
        "ready" => "Draft · not sent",
        "sent" if source.is_empty() => "Sent message",
        "sent" => "Sent reply",
        "queued" => "Waiting for sender",
        "sending" => "Sending",
        _ => "Delivery uncertain",
    }
    .to_owned();
    Message {
        slack: None,
        mail: Incoming {
            id: format!("<reply:{id}>"),
            fingerprint: format!("{id}:{revision}"),
            timestamp,
            date: chrono::DateTime::from_timestamp(timestamp, 0)
                .unwrap()
                .to_rfc2822(),
            from: row.get::<_, Option<String>>("sender").unwrap_or_default(),
            to: row
                .get::<_, Option<String>>("recipient")
                .unwrap_or_default(),
            cc: row.get::<_, Vec<String>>("cc").join(", "),
            subject: row.get("subject"),
            summary,
            seen: true,
            invoice_files: vec![],
            invoice_pending: false,
        },
        thread: row.get::<_, Uuid>("thread_id").to_string(),
        thread_summaries: Default::default(),
        issue: row.get("task_key"),
        contexts: vec![context.clone()],
        excluded_contexts: vec![],
        reviewed_contexts: vec![context],
        note: None,
        reviewed: true,
        ignored: false,
        similar_ignored: false,
        similar_example: false,
        similarity_pending: false,
        revision,
        triage_contexts: vec![],
        route: if requested {
            "confirmation-requested"
        } else if source.is_empty() {
            "outgoing"
        } else {
            "reply"
        }
        .into(),
        reply: Some(Reply {
            id,
            source,
            state,
            body: row.get::<_, Option<String>>("body").unwrap_or_default(),
            problem: row.get("problem"),
            senders: row.get("reply_senders"),
            bcc: blind_copy(&row),
        }),
    }
}

pub(in super::super) fn project(tx: &mut Transaction, messages: &mut Vec<Message>) -> Result<()> {
    let mut replies = HashMap::<String, Vec<_>>::new();
    let mut originals = HashMap::new();
    let mut standalone = Vec::new();
    // An original can name a task directly or acquire one from an answer.
    // A task-linked, moved or explicitly detached mailbox copy takes precedence.
    for row in tx.query(
        &format!(
            "SELECT p.* FROM ({PROJECTION}) p
             LEFT JOIN ({}) sent ON sent.id=p.id AND sent.source IS NULL
             WHERE p.task_key IS NOT NULL AND (sent.id IS NULL OR NOT EXISTS (
                 SELECT FROM pilot.sources s JOIN pilot.messages m ON m.id=s.message_id
                 WHERE s.external_id=sent.external_id AND s.sender=sent.sender
                   AND (m.issue_id IS NOT NULL OR m.detached OR s.suppressed
                        OR (m.reviewed_at IS NOT NULL AND NOT p.context=ANY(m.contexts)))
             )) ORDER BY p.created_at,p.id",
            db::SENT_MAIL
        ),
        &[],
    )? {
        if let Some(source) = row.get::<_, Option<String>>("source") {
            replies.entry(source).or_default().push(row);
        } else {
            let explicit: bool = row.get("explicit_task");
            let original = message(row);
            if explicit {
                standalone.push(original.thread.clone());
            }
            originals.insert(original.thread.clone(), original);
        }
    }
    if replies.is_empty() && originals.is_empty() {
        return Ok(());
    }
    let mut linked = Vec::with_capacity(messages.len() + replies.len() + originals.len());
    for source in messages.drain(..) {
        // Anchor once, before the first visible answer on the same task.
        // A single thread can have siblings reassigned to different tasks.
        if let Some(original) = originals.get(&source.thread)
            && original.issue == source.issue
            && original
                .contexts
                .iter()
                .any(|c| source.contexts.contains(c))
            && let Some(original) = originals.remove(&source.thread)
        {
            linked.push(original);
        }
        let rows = replies.remove(&source.mail.id).unwrap_or_default();
        linked.push(source);
        linked.extend(rows.into_iter().map(message));
    }
    // Explicit links need no incoming anchor, even on a task with no mail.
    linked.extend(
        standalone
            .into_iter()
            .filter_map(|id| originals.remove(&id)),
    );
    *messages = linked;
    Ok(())
}

pub(in super::super) fn attach_choices(client: &mut Client, context: &str) -> Result<Value> {
    ensure!(db::context(client, context)?, "Unknown context");
    let rows = client.query(
        "SELECT d.id,d.revision,d.recipient,v.subject
         FROM pilot.draft_scope v JOIN pilot.drafts d ON v.id=d.id
         WHERE v.context=$1 AND d.source IS NULL AND d.state='ready' AND d.task_id IS NULL
         ORDER BY d.changed_at DESC,d.id",
        &[&context],
    )?;
    Ok(serde_json::to_value(
        rows.into_iter()
            .map(|row| DraftChoice {
                id: row.get("id"),
                revision: row.get("revision"),
                to: row.get("recipient"),
                subject: row.get("subject"),
            })
            .collect::<Vec<_>>(),
    )?)
}

pub(in super::super) fn outbox(client: &mut Client, context: &str) -> Result<Value> {
    ensure!(db::context(client, context)?, "Unknown context");
    // Active drafts and explicit requests stay ahead of recent history.
    let rows = client.query(
        &format!(
            "{PROJECTION} WHERE v.context=$1
        ORDER BY v.requested DESC,(d.state='sent'),d.changed_at DESC,d.id LIMIT 96"
        ),
        &[&context],
    )?;
    Ok(serde_json::to_value(
        rows.into_iter().map(message).collect::<Vec<_>>(),
    )?)
}

fn draft_task(tx: &mut Transaction, context: &str, key: &str) -> Result<Uuid> {
    let number = super::super::tasks::number(key)?;
    Ok(tx
        .query_opt(
            "SELECT id FROM pilot.issues WHERE context=$1 AND number=$2 AND NOT external_origin AND merged_into IS NULL",
            &[&context, &number],
        )?
        .context("Task unavailable in this context")?
        .get(0))
}

pub(in super::super) fn edit(client: &mut Client, edit: DraftEdit, enabled: bool) -> Result<Value> {
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    if let Some(receipt) = db::begin_command(&mut tx, edit.request_id, &digest(&("draft", &edit))?)?
    {
        return Ok(receipt);
    }
    let row = tx.query_opt(
        "SELECT d.state,d.sender,l.reply_senders,coalesce(l.sender_checked>now()-interval '45 seconds',false),d.recipient,d.cc,
                l.context_settings->'always_bcc'->>d.sender AS bcc,v.context,d.source
         FROM pilot.drafts d JOIN pilot.draft_scope v ON v.id=d.id CROSS JOIN pilot.live l
         WHERE d.id=$1 AND d.revision=$2
         FOR UPDATE OF d", &[&edit.id,&edit.revision])?
        .context("Draft changed. Refresh and review it again")?;
    let state: &str = row.get(0);
    let senders: Vec<String> = row.get(2);
    let mut sender: Option<String> = row.get(1);
    let mut body = None;
    let mut cc = None;
    ensure!(
        edit.cc.is_none() || matches!(edit.action.as_str(), "cc" | "send"),
        "Unexpected CC field"
    );
    ensure!(
        edit.bcc.is_none() || edit.action == "send",
        "Unexpected BCC field"
    );
    let mut bcc = None;
    let mut task_id = None;
    let new_state = match (edit.action.as_str(), state, edit.body.as_deref()) {
        ("discard", "pending" | "ready" | "failed", None) => "discarded",
        ("retry", "failed", None) => "pending",
        ("edit", "ready", Some(text)) => {
            ensure!(
                body_valid(text),
                "Use nonempty plain text up to 32768 bytes"
            );
            body = Some(text);
            "ready"
        }
        ("from", "ready", Some(value)) => {
            ensure!(
                senders.iter().any(|s| s == value),
                "Choose a configured sender"
            );
            sender = Some(value.to_owned());
            "ready"
        }
        ("cc", "ready", None) => {
            let to: &str = row.get("recipient");
            cc = Some(normalize_cc(to, edit.cc.context("Missing CC list")?)?);
            "ready"
        }
        ("task", "ready", Some(key)) => {
            ensure!(
                row.get::<_, Option<&str>>("source").is_none(),
                "A reply inherits its task from the source message"
            );
            if !key.is_empty() {
                task_id = Some(draft_task(&mut tx, row.get("context"), key)?);
            }
            "ready"
        }
        ("send", "ready", None) => {
            // Older clients cannot display CC on their approval screens.
            // Never authorize an envelope with recipients they did not show.
            let expected: Vec<String> = row.get("cc");
            ensure!(
                edit.cc.as_deref().unwrap_or_default() == expected,
                "Update the client and review all CC recipients before sending"
            );
            // Settings saves and draft approvals hold the same transaction
            // lock. Never let a client choose a hidden recipient or approve
            // a new setting that wasn't displayed on its review screen.
            bcc = blind_copy(&row);
            ensure!(
                edit.bcc == bcc,
                "Check Always BCC. Refresh or update the client and review again"
            );
            ensure!(
                enabled && row.get::<_, bool>(3),
                "Sender offline. The reply remains a draft"
            );
            ensure!(
                sender.as_ref().is_some_and(|s| senders.contains(s)),
                "Choose a sending account"
            );
            "queued"
        }
        _ => anyhow::bail!("Action unavailable. Review the current draft"),
    };
    tx.execute(
        "UPDATE pilot.drafts SET state=$2,revision=revision+1,changed_at=now(),lease_until=NULL,
        body=CASE WHEN $2='discarded' THEN NULL ELSE coalesce($3,body) END,sender=$4,problem=NULL,
        cc=coalesce($5,cc),bcc=$6,review_revision=NULL,
        task_id=CASE WHEN $7 THEN $8 ELSE task_id END
        WHERE id=$1",
        &[
            &edit.id,
            &new_state,
            &body,
            &sender,
            &cc,
            &bcc,
            &(edit.action == "task"),
            &task_id,
        ],
    )?;
    let result = json!({"request_id":edit.request_id,"id":edit.id,"state":new_state});
    db::finish_command(&mut tx, edit.request_id, &result)?;
    tx.commit()?;
    Ok(result)
}

// This protocol is deliberately absent from both state.sock and worker.sock.
#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum Submission {
    NextSubmission {
        senders: Vec<String>,
    },
    SubmissionResult {
        id: Uuid,
        revision: i64,
        outcome: Outcome,
    },
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Outcome {
    Sent,
    Rejected,
    Unsent,
    Unknown,
}

pub(super) fn submission(client: &mut Client, op: Submission) -> Result<Value> {
    match op {
        Submission::NextSubmission { senders } => claim(client, &senders),
        Submission::SubmissionResult {
            id,
            revision,
            outcome,
        } => {
            let (state, problem) = match outcome {
                Outcome::Sent => ("sent", None),
                Outcome::Rejected => (
                    "ready",
                    Some(
                        "SMTP refused delivery. Check the recipients and account before approving again.",
                    ),
                ),
                Outcome::Unsent => (
                    "ready",
                    Some("Submission could not start. Check the draft and account."),
                ),
                Outcome::Unknown => (
                    "unknown",
                    Some("No reliable SMTP receipt. Check delivery before replying again."),
                ),
            };
            let n = client.execute(
                "UPDATE pilot.drafts SET state=$3,problem=$4,revision=revision+1,changed_at=now()
                WHERE state='sending' AND id=$1 AND revision=$2",
                &[&id, &revision, &state, &problem],
            )?;
            Ok(json!(n == 1))
        }
    }
}

fn claim(client: &mut Client, senders: &[String]) -> Result<Value> {
    ensure!(
        (1..=64).contains(&senders.len())
            && senders
                .iter()
                .enumerate()
                .all(|(i, s)| address(s) && !senders[..i].contains(s)),
        "Invalid sender configuration"
    );
    let mut tx = client.transaction()?;
    // Only the private sender supplies the account list. Losing an account
    // invalidates approvals; never substitute a different From during delivery.
    let changed = tx
        .query_one("SELECT reply_senders<>$1 FROM pilot.live", &[&senders])?
        .get::<_, bool>(0);
    if changed {
        tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
        tx.execute("UPDATE pilot.drafts SET revision=revision+1,
            sender=CASE WHEN sender=ANY($1) THEN sender END,
            state='ready',problem=CASE WHEN state='queued' THEN 'Accounts changed. Review again.' ELSE problem END
            WHERE state IN ('ready','queued')",&[&senders])?;
    }
    tx.execute("UPDATE pilot.live SET reply_senders=$1,sender_checked=now()
        WHERE reply_senders<>$1 OR sender_checked IS NULL OR sender_checked<now()-interval '10 seconds'",
        &[&senders])?;
    let row = tx.query_opt(
        "WITH job AS (
            SELECT d.id FROM pilot.drafts d JOIN pilot.draft_scope v ON v.id=d.id
            WHERE d.state='queued' AND d.sender=ANY($1) AND d.changed_at>now()-interval '1 minute'
            ORDER BY d.changed_at LIMIT 1 FOR UPDATE OF d SKIP LOCKED)
        UPDATE pilot.drafts d SET state='sending',revision=revision+1,changed_at=now()
        FROM job WHERE d.id=job.id AND d.state='queued'
        RETURNING jsonb_build_object('id',d.id,'revision',d.revision,'from',d.sender,'to',d.recipient,'cc',d.cc,
            'bcc',d.bcc,'subject',d.subject,'body',d.body,'parent',d.parent,'references',d.refs)", &[&senders])?;
    // The operation is never offered again, even if this socket is lost.
    tx.commit()?;
    Ok(row.map_or(Value::Null, |r| r.get(0)))
}

pub(in super::super) fn reset_sender(client: &mut Client) -> Result<()> {
    client.execute("UPDATE pilot.live SET sender_checked=NULL", &[])?;
    // A restart is not consent to resume delivery. No claim can leave the
    // server before 'sending' has committed.
    client.execute(
        "UPDATE pilot.drafts SET revision=revision+1,state='ready',
        problem='Sender restarted before submission. Review again.' WHERE state='queued'",
        &[],
    )?;
    Ok(())
}

pub(super) fn expire(client: &mut Client) -> Result<()> {
    // A worker might have died after dispatch. Only a human can authorize
    // another generation for this revision, even if a receipt was lost.
    client.execute(
        "UPDATE pilot.drafts SET state='failed',revision=revision+1,changed_at=now(),lease_until=NULL,
            problem='Generation interrupted. Review and retry explicitly.'
         WHERE state='pending' AND generation_attempt IS NOT NULL AND lease_until<=now()",
        &[],
    )?;
    client.execute(
        "UPDATE pilot.drafts SET state='unknown',revision=revision+1,
            problem='SMTP receipt lost. Check delivery before replying again.'
        WHERE state='sending' AND changed_at<now()-interval '2 minutes'",
        &[],
    )?;
    client.execute(
        "UPDATE pilot.drafts SET state='ready',revision=revision+1,
            problem='Sender was offline. Review again.'
        WHERE state='queued' AND changed_at<=now()-interval '1 minute'",
        &[],
    )?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_a_unique_recipient_match_or_an_explicit_default_selects_from() {
        let home = "alex@home.test";
        let work = "alex@office.test";
        let accounts = [work.to_owned(), home.to_owned()];
        assert_eq!(resolve_sender(&accounts, None, &[]), None);
        assert_eq!(resolve_sender(&accounts[..1], None, &[]), None);
        assert_eq!(
            resolve_sender(&accounts[..1], Some(home), &accounts[1..]),
            None
        );
        assert_eq!(resolve_sender(&accounts, Some(home), &[]), Some(home));
        assert_eq!(
            resolve_sender(&accounts, Some(home), &accounts[..1]),
            Some(work)
        );
        assert_eq!(resolve_sender(&accounts, None, &accounts), None);
        assert_eq!(resolve_sender(&accounts, Some(home), &accounts), Some(home));
        assert_eq!(
            resolve_sender(&accounts, None, &["alex+alias@home.test".into()]),
            None
        );
    }

    #[test]
    fn cc_is_explicit_bounded_and_unambiguous() {
        let to = "main@example.test";
        assert!(normalize_cc(to, vec![]).unwrap().is_empty());
        assert_eq!(
            normalize_cc(to, vec!["Copy+tag@EXAMPLE.Test".into()]).unwrap(),
            ["Copy+tag@example.test"]
        );
        for copy in [
            "",
            "Main@EXAMPLE.test",
            "Name <copy@example.test>",
            "a@example.test,b@example.test",
            "a@example.test\nBcc: other@example.test",
            "-flag@example.test",
            "copy@in..valid",
            &format!("copy@{}.test", "x".repeat(64)),
        ] {
            assert!(normalize_cc(to, vec![copy.into()]).is_err());
        }
        assert!(
            normalize_cc(
                to,
                vec!["copy@example.test".into(), "COPY@example.test".into()]
            )
            .is_err()
        );
        let mut copies: Vec<_> = (0..21).map(|i| format!("name{i}@example.test")).collect();
        assert!(normalize_cc(to, copies.clone()).is_err());
        copies.pop();
        assert_eq!(normalize_cc(to, copies.clone()).unwrap(), copies);
    }
}
