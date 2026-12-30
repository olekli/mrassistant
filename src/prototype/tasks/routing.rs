//! Association is limited to the provisional task created by a reader's
//! needs-action. No model result or review accepts a free-form destination.
use super::{Edit, Result, Transaction, Uuid, Value, ensure, number, parent};
use anyhow::Context;

/// Only combine a single untouched decision. Never orphan personal edits,
/// another thread, a child, a draft or an existing calendar reservation.
/// The source and destination rows and the routing lock must already be held.
pub(in super::super) fn mergeable(tx: &mut Transaction, id: Uuid) -> Result<bool> {
    Ok(tx.query_opt(
        "SELECT 1 FROM pilot.issues i JOIN pilot.readable_messages origin
             ON origin.id=coalesce(i.route_message,i.clarification->>'message') AND origin.issue_id=i.id
         WHERE i.id=$1 AND NOT i.completed AND i.category='needs-action'
           AND i.parent_id IS NULL AND i.note IS NULL AND NOT i.note_pending
           AND NOT i.project_manual AND (cardinality(i.manual_fields)=0 OR
               (i.clarification->>'action'='link' AND i.revision=(i.clarification->>'source_revision')::bigint))
           AND i.remote_id IS NULL
           AND NOT EXISTS(SELECT FROM pilot.todoist_links WHERE kind='item' AND local_id=i.id::text)
           AND i.checklist='[]' AND NOT EXISTS(SELECT FROM pilot.issues WHERE parent_id=i.id)
           AND NOT EXISTS(SELECT FROM pilot.task_windows WHERE issue_id=i.id)
           AND NOT EXISTS(SELECT FROM pilot.appointments WHERE issue_id=i.id)
           AND NOT EXISTS(SELECT FROM pilot.outbox WHERE issue_id=i.id)
           AND NOT EXISTS(SELECT FROM pilot.threads WHERE issue_id=i.id AND id<>origin.thread_id)
           AND NOT EXISTS(SELECT FROM pilot.messages m WHERE m.issue_id=i.id AND
               (m.thread_id<>origin.thread_id OR
                (m.id<>origin.id AND (m.message_note IS NOT NULL OR m.disposition IS NOT NULL))))
           AND NOT EXISTS(SELECT FROM pilot.instructions WHERE issue_id=i.id
               AND message_id IS DISTINCT FROM origin.id)
           AND NOT EXISTS(SELECT FROM pilot.drafts d WHERE d.task_id=i.id OR
               EXISTS(SELECT FROM pilot.messages m WHERE m.issue_id=i.id AND m.id=d.source))",
        &[&id])?.is_some())
}

/// Keep the old row as a receipt, invisible to both task lists and ineligible
/// for future actions. This needs no DELETE privilege on user tasks.
pub(in super::super) fn combine(tx: &mut Transaction, id: Uuid, target: Uuid) -> Result<()> {
    ensure!(
        id != target && mergeable(tx, id)?,
        "Task changed. Review the correspondence again"
    );
    tx.execute(
        "UPDATE pilot.issues SET completed=true, merged_into=$2, route_message=NULL,
            clarification=NULL WHERE id=$1",
        &[&id, &target],
    )?;
    tx.execute(
        "UPDATE pilot.instructions SET issue_id=$2 WHERE issue_id=$1",
        &[&id, &target],
    )?;
    tx.execute(
        "UPDATE pilot.threads SET issue_id=$2 WHERE issue_id=$1",
        &[&id, &target],
    )?;
    ensure!(
        tx.execute(
            "UPDATE pilot.messages SET issue_id=$2,revision=revision+1 WHERE issue_id=$1",
            &[&id, &target]
        )? > 0,
        "Original message unavailable"
    );
    Ok(())
}

pub(in super::super) fn save_review(tx: &mut Transaction, id: Uuid, review: Value) -> Result<()> {
    // task_revised increments the revision on this write. A subsequent
    // change to either task or to the evidence invalidates the suggestion.
    ensure!(
        tx.execute(
            "UPDATE pilot.issues SET clarification=$2::jsonb ||
        jsonb_build_object('source_revision',revision+1) WHERE id=$1 AND NOT completed",
            &[&id, &review]
        )? == 1,
        "Task changed"
    );
    Ok(())
}

pub(super) fn resolve(tx: &mut Transaction, edit: &Edit, dismiss: bool) -> Result<i64> {
    let n = number(&edit.key)?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    if !dismiss {
        tx.query_one("SELECT pg_advisory_xact_lock(18720004)", &[])?;
    }
    let row = tx
        .query_opt(
            "SELECT id,context,clarification,completed FROM pilot.issues
        WHERE number=$1 AND revision=$2 AND clarification IS NOT NULL FOR UPDATE",
            &[&n, &edit.revision],
        )?
        .context("Task changed or clarification already resolved")?;
    let id: Uuid = row.get(0);
    if dismiss {
        tx.execute(
            "UPDATE pilot.issues SET clarification=NULL WHERE id=$1",
            &[&id],
        )?;
        return Ok(n);
    }
    let context: &str = row.get(1);
    let review: Value = row.get(2);
    ensure!(
        !row.get::<_, bool>(3) && review["source_revision"] == edit.revision,
        "Task changed. Review the correspondence again"
    );
    let key = review["target"]
        .as_str()
        .context("No task association proposed")?;
    let destination = number(key)?;
    let target:Uuid=tx.query_opt(
        "SELECT t.id FROM pilot.issues t JOIN pilot.issues i ON i.id=$1 AND i.context=t.context
         JOIN pilot.readable_messages m ON m.issue_id=i.id AND m.id=i.clarification->>'message'
         WHERE t.number=$2 AND t.id<>i.id AND NOT t.completed AND t.route_message IS NULL
           AND t.revision=(i.clarification->>'target_revision')::bigint
           AND m.revision=(i.clarification->>'message_revision')::bigint
           AND NOT EXISTS(SELECT FROM pilot.contexts WHERE name=t.context AND archived)
           AND NOT EXISTS(SELECT FROM pilot.instructions WHERE issue_id=i.id AND consumed_at IS NULL)
         FOR UPDATE OF t", &[&id,&destination])?
        .context("Suggestion changed. Review the correspondence again")?.get(0);
    match review["action"].as_str() {
        Some("subtask") => {
            ensure!(parent(tx, id, context, key)? == target, "Parent changed");
            tx.execute(
                "UPDATE pilot.issues SET parent_id=$2, clarification=NULL WHERE id=$1",
                &[&id, &target],
            )?;
            Ok(n)
        }
        Some("link") => {
            combine(tx, id, target)?;
            tx.execute(
                "UPDATE pilot.issues SET revision=revision+1 WHERE id=$1",
                &[&target],
            )?;
            Ok(destination)
        }
        _ => anyhow::bail!("No task association proposed"),
    }
}
