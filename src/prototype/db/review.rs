//! Explicit mail decisions. Changes to a message, the default route for future
//! mail, its pending note and the command receipt commit in one transaction.
use super::super::{Incoming, Review, mail, parse_line, samples::SampleTodo, tasks};
use super::{begin_command, finish_command};
use anyhow::{Context, Result, bail, ensure};
use postgres::Transaction;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use uuid::Uuid;

mod deadline;
pub(in super::super) use deadline::note_deadline;

// Resolve relative directives on the day the note was dictated, even when
// the worker processes it later. A mistranscribed date keeps the default.
pub(in super::super) fn email_me_deadline(mail: &Incoming, text: &str) -> Result<Option<String>> {
    let sent = || crate::triage_decision::source_date(Some(&mail.date), mail.timestamp);
    deadline::initial(&mail.date, mail.timestamp, Some(text), sent)
        .or_else(|_| deadline::initial(&mail.date, mail.timestamp, None, sent))
}

fn create_task(
    tx: &mut Transaction,
    msg: &Incoming,
    context: &str,
    action: &str,
    instruction: Option<&str>,
    sample: Option<&SampleTodo>,
) -> Result<Uuid> {
    let title: String = msg.subject.trim().chars().take(350).collect();
    let title = if title.is_empty() {
        "Untitled correspondence"
    } else {
        &title
    };
    let id = Uuid::new_v4();
    let external = msg.id.starts_with("slack:") || msg.id.starts_with("imap:");
    let deadline = if action == "needs-action" && sample.is_none() {
        deadline::initial(&msg.date, msg.timestamp, instruction, || {
            let zone = super::super::agenda::timezone();
            let today: String = tx
                .query_one("SELECT (now() AT TIME ZONE $1::text)::date::text", &[&zone])?
                .get(0);
            Ok(today.parse()?)
        })?
    } else {
        None
    };
    tx.execute(
        "INSERT INTO pilot.issues(id,title,summary,category,context,external_origin,deadline,summary_from_mail,route_message)
         VALUES ($1,$2,$3,$4,$5,$6,$7::text::date,true,
             CASE WHEN $4='needs-action' AND EXISTS(SELECT FROM pilot.live) THEN $8 END)",
        &[
            &id,
            &title,
            &msg.summary,
            &action,
            &context,
            &external,
            &deadline,
            &msg.id,
        ],
    )?;
    if let Some(task) = sample {
        // Imported examples never enqueue provider work.
        tx.execute(
            "UPDATE pilot.issues SET title=$2, priority=$3, deadline=$4::text::date,
             scheduled=$5, completed=$6 WHERE id=$1",
            &[
                &id,
                &task.title,
                &task.priority,
                &task.deadline,
                &task.scheduled,
                &task.completed,
            ],
        )?;
        tasks::sample(tx, id, &msg.id)?;
    } else if tx.query_opt("SELECT 1 FROM pilot.live", &[])?.is_none() {
        tx.execute(
            "INSERT INTO pilot.outbox(operation,issue_id) VALUES ($1,$2)",
            &[&Uuid::new_v4(), &id],
        )?;
    }
    Ok(id)
}

fn link(
    tx: &mut Transaction,
    thread: Uuid,
    message: &str,
    target: Option<Uuid>,
    first_assignment: bool,
) -> Result<()> {
    tx.execute(
        "UPDATE pilot.messages SET issue_id=$2,detached=$2::uuid IS NULL WHERE id=$1",
        &[&message, &target],
    )?;
    if first_assignment {
        // A first assignment also associates existing correspondence, except
        // messages explicitly detached or moved to a different context.
        if tx.execute(
            "UPDATE pilot.threads t SET issue_id=i.id FROM pilot.issues i
             WHERE t.id=$1 AND t.issue_id IS NULL AND i.id=$2 AND i.context=ANY(t.contexts)",
            &[&thread, &target],
        )? != 0
        {
            // Inheritance is not a decision on a sibling. Two simultaneous
            // first reviews can both contribute a note to the single task.
            tx.execute(
                "UPDATE pilot.messages m SET issue_id=i.id FROM pilot.issues i
                 WHERE m.thread_id=$1 AND m.issue_id IS NULL AND NOT m.detached
                   AND i.id=$2 AND i.context=ANY(m.contexts)",
                &[&thread, &target],
            )?;
        }
    } else {
        // Corrections never rewrite siblings. Keep their default route while
        // at least one message still uses it.
        tx.execute(
            "UPDATE pilot.threads t SET issue_id=$2 WHERE id=$1
             AND NOT EXISTS (SELECT 1 FROM pilot.messages m
                             WHERE m.thread_id=t.id AND m.issue_id=t.issue_id)
             AND ($2::uuid IS NULL OR EXISTS (SELECT 1 FROM pilot.issues i
                                        WHERE i.id=$2 AND i.context=ANY(t.contexts)))",
            &[&thread, &target],
        )?;
    }
    // A message note belongs to its message, including across relinking.
    tx.execute(
        "UPDATE pilot.instructions n SET issue_id=m.issue_id FROM pilot.messages m
         WHERE n.message_id=m.id AND m.thread_id=$1 AND n.consumed_at IS NULL
           AND n.issue_id IS DISTINCT FROM m.issue_id",
        &[&thread],
    )?;
    Ok(())
}

fn suppress(tx: &mut Transaction, msg: &Incoming, action: &str) -> Result<()> {
    let ids = if action == "ignore-sender" {
        let address = mail::mailbox(&msg.from).context("Choose mail with a single From address")?;
        tx.execute(
            "INSERT INTO pilot.ignored_senders(address) VALUES ($1) ON CONFLICT DO NOTHING",
            &[&address],
        )?;
        if tx.query_opt("SELECT 1 FROM pilot.live", &[])?.is_some() {
            tx.query(
                "SELECT message_id FROM pilot.sources WHERE sender=$1 AND routed",
                &[&address],
            )?
            .into_iter()
            .map(|r| r.get::<_, String>(0))
            .collect::<Vec<_>>()
        } else {
            tx.query("SELECT id,headers->>'from' FROM pilot.messages", &[])?
                .into_iter()
                .filter(|r| mail::mailbox(r.get(1)).as_ref() == Some(&address))
                .map(|r| r.get::<_, String>(0))
                .collect::<Vec<_>>()
        }
    } else {
        vec![msg.id.clone()]
    };
    // Retain original mail and tasks. Stop showing derived summaries and
    // pending instructions from these messages in task updates.
    tx.execute(
        "UPDATE pilot.issues i SET summary='Source mail ignored' FROM pilot.messages m
         WHERE m.id=ANY($1) AND (i.id=m.issue_id OR i.created_at=m.reviewed_at)
           AND i.summary=m.headers->>'summary'",
        &[&ids],
    )?;
    tx.execute(
        "UPDATE pilot.instructions SET issue_id=NULL
         WHERE message_id=ANY($1) AND consumed_at IS NULL",
        &[&ids],
    )?;
    tx.execute(
        "UPDATE pilot.messages SET headers=headers || '{\"summary\":\"\"}', issue_id=NULL,message_note=NULL,
         detached=true, disposition=$2, reviewed_at=now(), reviewed_contexts=contexts,finance_documents=NULL,
         revision=revision+1 WHERE id=ANY($1)",
        &[&ids, &action],
    )?;
    Ok(())
}

fn set_contexts(
    tx: &mut Transaction,
    message: &str,
    thread: Uuid,
    contexts: &[String],
) -> Result<()> {
    tx.execute(
        "UPDATE pilot.messages SET contexts=$2 WHERE id=$1",
        &[&message, &contexts],
    )?;
    tx.execute(
        "UPDATE pilot.threads t SET contexts=$2,excluded_contexts=(SELECT excluded_contexts FROM pilot.messages WHERE id=$3),
         issue_id=(SELECT i.id FROM pilot.issues i WHERE i.id=t.issue_id AND i.context=ANY($2::text[]))
         WHERE t.id=$1",
        &[&thread, &contexts, &message],
    )?;
    Ok(())
}

pub(in super::super) fn apply_review(
    tx: &mut Transaction,
    review: &Review,
    sample: Option<&SampleTodo>,
) -> Result<Value> {
    let (action, arg) = parse_line(&review.line)?;
    let digest = format!("{:x}", Sha256::digest(serde_json::to_vec(review)?));
    if let Some(result) = begin_command(tx, review.request_id, &digest)? {
        return Ok(result);
    }
    // Share the mailbox routing lock with ingestion. This also serializes
    // sender-wide suppression and two first decisions on the same thread.
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    let row = tx.query_opt(
        "SELECT headers,revision,thread_id,issue_id,contexts,reviewed_contexts
         FROM pilot.messages WHERE id=$1 AND coalesce(disposition,'') NOT IN ('ignore','ignore-sender')
         AND NOT EXISTS(SELECT FROM pilot.slack_threads sl WHERE sl.message_id=$1 AND sl.posts='[]')
         FOR UPDATE",
        &[&review.message_id],
    )?.context("Unknown or ignored pilot message")?;
    let msg: Incoming = serde_json::from_value(row.get(0))?;
    let thread: Uuid = row.get(2);
    let mut issue: Option<Uuid> = row.get(3);
    let mut contexts: Vec<String> = row.get(4);
    let mut reviewed: Vec<String> = row.get(5);
    let context = review
        .context
        .clone()
        .unwrap_or_else(|| contexts[0].clone());
    ensure!(
        contexts.contains(&context),
        "Select one of this message's contexts"
    );
    let external = msg.id.starts_with("slack:") || msg.id.starts_with("imap:");
    if external {
        ensure!(
            !matches!(
                action,
                "ignore-sender"
                    | "ignore-similar"
                    | "unignore-similar"
                    | "link-order"
                    | "reassign-order"
                    | "unlink-order"
                    | "ack-reminder"
            ),
            "This action is unavailable for this source"
        );
        let destination = matches!(action, "wrong-context" | "add-context")
            .then_some(arg)
            .flatten();
        for name in std::iter::once(context.as_str()).chain(destination) {
            ensure!(
                tx.query_opt(
                    "SELECT 1 FROM pilot.contexts WHERE name=$1 AND NOT archived
                        AND (triage_enabled OR ($2 AND ledger='invoices'))",
                    &[&name, &msg.id.starts_with("imap:")]
                )?
                .is_some(),
                "Choose an active context with Triage"
            );
        }
    }
    let edit = matches!(
        action,
        "unignore-similar"
            | "assign-task"
            | "reassign-task"
            | "unlink-task"
            | "message-note"
            | "link-order"
            | "reassign-order"
            | "unlink-order"
            | "ack-reminder"
    );
    ensure!(
        row.get::<_, i64>(1) == review.revision && (edit || !reviewed.contains(&context)),
        "Already reviewed or changed. Refresh before deciding"
    );
    let mut created = false;
    let mut mark = false;
    match action {
        "link-order" | "reassign-order" | "unlink-order" | "ack-reminder" => {
            ensure!(
                tx.query_opt("SELECT 1 FROM pilot.contexts WHERE name=$1 AND ledger='orders' AND NOT archived", &[&context])?.is_some(),
                "Select the Orders context first"
            );
            super::super::orders::assign(tx, &msg.id, action, arg)?;
        }
        "ignore-similar" | "unignore-similar" => {
            ensure!(
                action == "unignore-similar" || issue.is_none(),
                "Message already linked to a task"
            );
            super::super::live::similarity::review(tx, &msg, action)?;
        }
        "ignore" | "ignore-sender" => {
            ensure!(issue.is_none(), "Message already linked to a task");
            suppress(tx, &msg, action)?;
        }
        "add-context" | "wrong-context" => {
            ensure!(issue.is_none(), "Message already linked to a task");
            let destination = arg.context("Choose a destination context")?;
            ensure!(super::context(tx, destination)?, "Unknown context");
            ensure!(
                !contexts.iter().any(|c| c == destination),
                "Already in that context"
            );
            if action == "wrong-context" {
                ensure!(
                    review.context.is_some() || contexts.len() == 1,
                    "Specify the source context"
                );
                contexts.retain(|c| c != &context);
            }
            contexts.push(destination.into());
            set_contexts(tx, &msg.id, thread, &contexts)?;
        }
        "acknowledge" => mark = true,
        "needs-reply" | "needs-action" => {
            if let Some(id) = issue {
                let task = tx.query_one(
                    "SELECT completed,context FROM pilot.issues WHERE id=$1 FOR UPDATE",
                    &[&id],
                )?;
                ensure!(
                    !task.get::<_, bool>(0),
                    "This task is complete. Reopen it before adding work"
                );
                ensure!(
                    task.get::<_, String>(1) == context,
                    "Use the linked task's context"
                );
            } else {
                issue = Some(create_task(tx, &msg, &context, action, arg, sample)?);
                link(tx, thread, &msg.id, issue, true)?;
                created = true;
            }
            mark = true;
        }
        "assign-task" | "reassign-task" => {
            let first = action == "assign-task";
            ensure!(
                first == issue.is_none(),
                "Task association changed. Refresh before assigning"
            );
            let number = tasks::number(arg.context("Choose a task")?)?;
            let task = tx
                .query_opt(
                    "SELECT id FROM pilot.issues WHERE number=$1 AND context=ANY($2) AND merged_into IS NULL",
                    &[&number, &contexts],
                )?
                .context("Choose a task in one of this message's contexts")?;
            let target: Uuid = task.get(0);
            ensure!(
                issue != Some(target),
                "This message is already linked to that task"
            );
            issue = Some(target);
            link(tx, thread, &msg.id, issue, first)?;
            mark = first;
        }
        "unlink-task" => {
            ensure!(issue.take().is_some(), "Message is not linked to a task");
            link(tx, thread, &msg.id, None, false)?;
        }
        "message-note" => (),
        _ => bail!("Unknown mail action"),
    }
    let note_pending =
        matches!(action, "needs-reply" | "needs-action" | "message-note") && arg.is_some();
    if note_pending || action == "message-note" {
        tx.execute(
            "UPDATE pilot.messages SET message_note=$2 WHERE id=$1",
            &[&msg.id, &arg],
        )?;
        // Retire previous text instead of silently mutating the old receipt.
        tx.execute(
            "UPDATE pilot.instructions SET consumed_at=now()
             WHERE message_id=$1 AND consumed_at IS NULL",
            &[&msg.id],
        )?;
        if let Some(note) = arg {
            tx.execute(
                "INSERT INTO pilot.instructions(id,issue_id,message_id,note,immediate) VALUES ($1,$2,$3,$4,true)",
                &[&review.request_id, &issue, &msg.id, &note],
            )?;
        }
    }
    if mark && !reviewed.contains(&context) {
        reviewed.push(context);
        tx.execute(
            "UPDATE pilot.messages SET disposition=$2,reviewed_at=now(),reviewed_contexts=$3
             WHERE id=$1",
            &[&msg.id, &action, &reviewed],
        )?;
    }
    if !matches!(
        action,
        "ignore" | "ignore-sender" | "ignore-similar" | "unignore-similar"
    ) {
        tx.execute(
            "UPDATE pilot.messages SET revision=revision+1 WHERE id=$1",
            &[&msg.id],
        )?;
    }
    let key = if let Some(id) = issue {
        let n: i64 = tx
            .query_one("SELECT number FROM pilot.issues WHERE id=$1", &[&id])?
            .get(0);
        Some(format!("PILOT-{n}"))
    } else {
        None
    };
    let mut receipt = json!({"request_id":review.request_id, "issue":key, "created":created,
                       "action":action,"note_pending":note_pending});
    if action == "needs-reply"
        && !external
        && note_pending
        && sample.is_none()
        && tx.query_opt("SELECT 1 FROM pilot.live", &[])?.is_some()
    {
        ensure!(
            tx.execute(
                "INSERT INTO pilot.drafts(id,source) VALUES($1,$2) ON CONFLICT DO NOTHING",
                &[&review.request_id, &msg.id],
            )? == 1,
            "This message already has a reply. Check it in Task"
        );
        receipt["draft"] = json!(review.request_id);
    }
    finish_command(tx, review.request_id, &receipt)?;
    Ok(receipt)
}
