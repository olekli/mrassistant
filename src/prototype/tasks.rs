//! Local edits are durable even while the Todoist adapter is offline.
use super::{Edit, Item, Project, Todo, db};
use anyhow::{Context, Result, bail, ensure};
use postgres::{Client, Transaction};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use uuid::Uuid;

pub(super) mod hierarchy;
pub(super) mod routing;
mod steps;
pub(super) use steps::{add_steps, existing_steps, step_permissions};

pub(super) fn sample(tx: &mut Transaction, id: Uuid, message: &str) -> Result<()> {
    tx.query_one("SELECT pilot.sample_task($1,$2)", &[&id, &message])?;
    Ok(())
}

pub(super) fn projects(tx: &mut Transaction) -> Result<Vec<Project>> {
    Ok(tx
        .query(
            "SELECT context,name FROM pilot.projects ORDER BY context,name",
            &[],
        )?
        .iter()
        .map(|r| Project {
            context: r.get(0),
            name: r.get(1),
        })
        .collect())
}

pub(super) fn list(tx: &mut Transaction) -> Result<Vec<Todo>> {
    // A child's path starts with its parent's path. Preserve the existing
    // priority and deadline ordering both at the root and among siblings.
    let rows = tx.query(
        "WITH RECURSIVE ranked AS (
            SELECT id,parent_id,
                row_number() OVER (ORDER BY completed,priority,deadline NULLS LAST,number) AS rank
            FROM pilot.issues WHERE merged_into IS NULL
         ), tree(id,path) AS (
            SELECT id,ARRAY[rank] FROM ranked WHERE parent_id IS NULL
            UNION ALL
            SELECT r.id,t.path || r.rank FROM ranked r JOIN tree t ON t.id=r.parent_id
         )
         SELECT i.number,i.title,i.summary,i.priority,i.deadline::text,i.scheduled,i.completed,
             ARRAY(SELECT note FROM pilot.instructions WHERE issue_id=i.id
                   AND consumed_at IS NULL ORDER BY created_at,id),
             CASE WHEN a.activated IS NOT NULL THEN coalesce(l.problem, CASE
                   WHEN NOT a.enabled THEN 'sync paused'
                   WHEN i.route_message IS NOT NULL OR (i.clarification IS NOT NULL AND l.remote_id IS NULL) THEN 'awaiting review'
                   WHEN i.completed AND l.remote_id IS NULL AND l.pending_since IS NULL THEN 'local only'
                   WHEN l.pending_since IS NOT NULL OR l.checked_version IS DISTINCT FROM i.revision THEN 'queued'
                   ELSE 'synced' END)
             ELSE coalesce(i.remote_problem, o.held, CASE WHEN o.issue_id IS NULL THEN 'local only'
                WHEN o.delivered_at IS NULL THEN 'queued' ELSE 'synced' END)
                || CASE WHEN o.issue_id IS NOT NULL AND i.completed <> i.remote_completed
                    THEN ' · local status' ELSE '' END END,
             coalesce(l.remote_id,i.remote_id),i.context,i.revision,i.project,p.number,i.note,i.checklist,
             CASE WHEN i.clarification IS NULL OR
                 (NOT i.completed AND i.revision=(i.clarification->>'source_revision')::bigint
                  AND target.revision=(i.clarification->>'target_revision')::bigint
                  AND m.revision=(i.clarification->>'message_revision')::bigint)
               THEN i.clarification
               ELSE i.clarification || '{\"action\":\"review\",\"target\":null}'::jsonb END
             ,coalesce((SELECT jsonb_agg(jsonb_build_object('id',r.id,'kind',r.kind,'field',r.field,
                 'base',r.evidence->'base','local',r.evidence->'local','remote',r.evidence->'remote',
                 'affected',coalesce(r.evidence->'affected','[]'::jsonb)) ORDER BY r.created_at,r.field)
                 FROM pilot.todoist_reviews r WHERE r.issue_id=i.id AND r.resolved_at IS NULL AND r.choice IS NULL),'[]')
         FROM tree JOIN pilot.issues i ON tree.id=i.id CROSS JOIN pilot.todoist_account a
         LEFT JOIN pilot.todoist_links l ON l.kind='item' AND l.local_id=i.id::text
         LEFT JOIN pilot.issues p ON i.parent_id=p.id
         LEFT JOIN pilot.outbox o ON i.id=o.issue_id
         LEFT JOIN pilot.issues target ON target.number=(i.clarification->>'number')::bigint
             AND target.context=i.context AND NOT target.completed
         LEFT JOIN pilot.readable_messages m ON m.id=i.clarification->>'message' AND m.issue_id=i.id
         ORDER BY tree.path",
        &[],
    )?;
    rows.iter()
        .map(|row| {
            Ok(Todo {
                key: format!("PILOT-{}", row.get::<_, i64>(0)),
                title: row.get(1),
                summary: row.get(2),
                priority: row.get(3),
                deadline: row.get(4),
                scheduled: row.get(5),
                completed: row.get(6),
                notes: row.get(7),
                sync: row.get(8),
                remote_id: row.get(9),
                context: row.get(10),
                revision: row.get(11),
                project: row.get(12),
                parent: row.get::<_, Option<i64>>(13).map(|n| format!("PILOT-{n}")),
                note: row.get(14),
                checklist: serde_json::from_value(row.get(15))?,
                sync_reviews: serde_json::from_value(row.get(17))?,
                clarification: row
                    .get::<_, Option<Value>>(16)
                    .map(serde_json::from_value)
                    .transpose()?,
            })
        })
        .collect()
}

pub(super) fn number(key: &str) -> Result<i64> {
    key.to_ascii_uppercase()
        .strip_prefix("PILOT-")
        .and_then(|n| n.parse().ok())
        .filter(|n| *n > 0)
        .context("Use a task key such as PILOT-1")
}

fn create(
    tx: &mut Transaction,
    title: &str,
    context: &str,
    parent: Option<Uuid>,
    project: Option<&str>,
) -> Result<i64> {
    ensure!(
        !title.is_empty() && title.chars().count() <= 350,
        "Use a task title of 1–350 characters"
    );
    if let Some(parent_id) = parent {
        hierarchy::check_parent(tx, parent_id, true)?;
    }
    // A mixed parent can have linked external messages even if the task
    // originated from primary mail. Child titles may include those sources.
    let row = tx.query_one(
        "INSERT INTO pilot.issues(id,title,summary,category,context,parent_id,project,external_origin)
         VALUES ($1,$2,'','needs-action',$3,$4,$5,
                 EXISTS(SELECT FROM pilot.issues WHERE id=$4 AND external_origin)
                 OR EXISTS(SELECT FROM pilot.messages WHERE issue_id=$4
                           AND (id LIKE 'imap:%' OR id LIKE 'slack:%')))
         RETURNING number",
        &[&Uuid::new_v4(), &title, &context, &parent, &project],
    )?;
    Ok(row.get(0))
}

fn parent(tx: &mut Transaction, id: Uuid, context: &str, key: &str) -> Result<Uuid> {
    let row = tx
        .query_opt(
            "WITH RECURSIVE ancestors AS (
            SELECT id,parent_id FROM pilot.issues WHERE number=$1 AND context=$2
            UNION
            SELECT p.id,p.parent_id FROM pilot.issues p JOIN ancestors a ON p.id=a.parent_id
         )
         SELECT id,EXISTS(SELECT 1 FROM ancestors WHERE id=$3)
         FROM pilot.issues WHERE number=$1 AND context=$2 AND merged_into IS NULL",
            &[&number(key)?, &context, &id],
        )?
        .context("Choose a parent task in the same context")?;
    ensure!(!row.get::<_, bool>(1), "This parent would create a cycle");
    Ok(row.get(0))
}

fn checklist(items: &mut Vec<Item>, action: &str, arg: &str) -> Result<()> {
    if action == "item" {
        ensure!(!arg.is_empty(), "Enter a checklist item");
        items.push(Item {
            text: arg.into(),
            done: false,
        });
    } else {
        let index = arg
            .parse::<usize>()
            .ok()
            .and_then(|n| n.checked_sub(1))
            .filter(|n| *n < items.len())
            .context("Use a checklist item number starting at 1")?;
        if action == "check" {
            items[index].done = !items[index].done;
        } else {
            items.remove(index);
        }
    }
    Ok(())
}

fn change(
    tx: &mut Transaction,
    edit: &Edit,
    action: &str,
    arg: &str,
    from_session: bool,
) -> Result<i64> {
    if action == "new-task" {
        ensure!(
            edit.revision == 0 && db::context(tx, &edit.key)?,
            "Choose a context to create a task"
        );
        return create(tx, arg, &edit.key, None, None);
    }
    let n = number(&edit.key)?;
    if matches!(action, "accept-suggestion" | "dismiss") {
        ensure!(
            !from_session && arg.is_empty(),
            "Review this suggestion in the reader"
        );
        return routing::resolve(tx, edit, action == "dismiss");
    }
    let row = tx
        .query_opt(
            "SELECT id,revision,context,project,checklist,completed
             FROM pilot.issues WHERE number=$1 AND merged_into IS NULL FOR UPDATE",
            &[&n],
        )?
        .context("Unknown task")?;
    ensure!(
        row.get::<_, i64>(1) == edit.revision,
        "Task changed. Refresh before editing"
    );
    let id: Uuid = row.get(0);
    let context: String = row.get(2);
    if matches!(action, "done" | "reopen" | "unproject" | "unparent") {
        ensure!(arg.is_empty(), "{action} takes no argument");
    }
    match action {
        "done" => hierarchy::complete(tx, id, None)?,
        "done-tree" => {
            ensure!(!from_session, "Review the subtasks in the reader");
            hierarchy::complete(tx, id, Some(arg))?;
        }
        "reopen" => hierarchy::reopen(tx, id)?,
        "resolve-sync" => {
            ensure!(!from_session, "Review synchronization in the reader");
            super::todoist::resolve(tx, id, arg)?;
        }
        "title" => {
            ensure!(
                !arg.is_empty() && arg.chars().count() <= 350,
                "Use a task title of 1–350 characters"
            );
            tx.execute("UPDATE pilot.issues SET title=$2,manual_fields=array_append(array_remove(manual_fields,'title'),'title') WHERE id=$1",&[&id,&arg])?;
        }
        "priority" => {
            let priority = priority(arg)?;
            tx.execute("UPDATE pilot.issues SET priority=$2,manual_fields=array_append(array_remove(manual_fields,'priority'),'priority') WHERE id=$1", &[&id,&priority])?;
        }
        "deadline" | "schedule" | "scheduled" => {
            let value = if action == "deadline" {
                date(arg)?.map(str::to_owned)
            } else {
                schedule(tx, arg)?
            };
            let sql = if action == "deadline" {
                "UPDATE pilot.issues SET deadline=$2::text::date,manual_fields=array_append(array_remove(manual_fields,'deadline'),'deadline') WHERE id=$1"
            } else {
                "UPDATE pilot.issues SET scheduled=$2,manual_fields=array_append(array_remove(manual_fields,'scheduled'),'scheduled') WHERE id=$1"
            };
            tx.execute(sql, &[&id, &value])?;
        }
        "project" | "unproject" => {
            let project = if action == "project" {
                let row = tx
                    .query_opt(
                        "SELECT name FROM pilot.projects
                         WHERE context=$1 AND lower(name)=lower($2)",
                        &[&context, &arg],
                    )?
                    .context("Choose an existing project in this context")?;
                Some(row.get::<_, String>(0))
            } else {
                None
            };
            tx.execute(
                "UPDATE pilot.issues SET project=$2,project_manual=true WHERE id=$1",
                &[&id, &project],
            )?;
        }
        "note" => {
            tx.execute(
                "UPDATE pilot.issues SET note=nullif($2,''),note_pending=($2<>''),note_changed=now(),
                 note_origin=CASE WHEN $3 THEN 'session' ELSE 'reader' END WHERE id=$1",
                &[&id, &arg, &from_session],
            )?;
        }
        "parent" | "unparent" => {
            let link = if action == "parent" {
                let target = parent(tx, id, &context, arg)?;
                hierarchy::check_parent(tx, target, !row.get::<_, bool>(5))?;
                Some(target)
            } else {
                None
            };
            tx.execute(
                "UPDATE pilot.issues SET parent_id=$2 WHERE id=$1",
                &[&id, &link],
            )?;
        }
        "item" | "check" | "remove-item" => {
            let mut items = serde_json::from_value(row.get(4))?;
            checklist(&mut items, action, arg)?;
            tx.execute(
                "UPDATE pilot.issues SET checklist=$2 WHERE id=$1",
                &[&id, &json!(items)],
            )?;
        }
        "subtask" => {
            return create(tx, arg, &context, Some(id), row.get(3));
        }
        _ => bail!("Unknown task command"),
    }
    Ok(n)
}

pub(super) fn edit(client: &mut Client, edit: &Edit) -> Result<Value> {
    scoped_edit(client, edit, None, None)
}

pub(super) fn scoped_edit(
    client: &mut Client,
    edit: &Edit,
    scope: Option<&str>,
    guard: Option<super::sessions::Guard>,
) -> Result<Value> {
    ensure!(
        edit.line.len() <= 8192 && !edit.line.chars().any(char::is_control),
        "Use one line of at most 8192 bytes"
    );
    let line = edit.line.trim();
    let (action, arg) = line.split_once(char::is_whitespace).unwrap_or((line, ""));
    let digest = format!("{:x}", Sha256::digest(serde_json::to_vec(edit)?));
    let mut tx = client.transaction()?;
    if let Some(guard) = guard {
        guard.check(&mut tx)?;
    }
    if matches!(
        action,
        "done" | "done-tree" | "reopen" | "parent" | "unparent" | "subtask" | "resolve-sync"
    ) {
        hierarchy::lock(&mut tx)?;
    }
    if let Some(context) = scope {
        if action == "new-task" {
            ensure!(context == edit.key, "Invalid task context");
        } else {
            tx.query_opt(
                "SELECT 1 FROM pilot.issues WHERE number=$1 AND context=$2 AND NOT external_origin FOR UPDATE",
                &[&number(&edit.key)?, &context],
            )?
            .context("Task unavailable")?;
        }
    }
    if let Some(receipt) = db::begin_command(&mut tx, edit.request_id, &digest)? {
        return Ok(receipt);
    }
    let n = change(&mut tx, edit, action, arg.trim(), scope.is_some())?;
    let receipt =
        json!({"action":action,"issue":format!("PILOT-{n}"),"request_id":edit.request_id});
    db::finish_command(&mut tx, edit.request_id, &receipt)?;
    tx.commit()?;
    Ok(receipt)
}

pub(super) fn project(
    client: &mut Client,
    request_id: Uuid,
    context: &str,
    name: &str,
) -> Result<Value> {
    let name = name.trim();
    ensure!(
        !name.is_empty() && name.chars().count() <= 120 && !name.chars().any(char::is_control),
        "Use a one-line project name of 1–120 characters"
    );
    let digest = format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(&("session-project", context, name))?)
    );
    let mut tx = client.transaction()?;
    if let Some(result) = db::begin_command(&mut tx, request_id, &digest)? {
        return Ok(result);
    }
    ensure!(db::context(&mut tx, context)?, "Unknown project context");
    let created = tx.execute(
        "INSERT INTO pilot.projects(context,name) VALUES($1,$2) ON CONFLICT DO NOTHING",
        &[&context, &name],
    )? == 1;
    let real: String = tx
        .query_one(
            "SELECT name FROM pilot.projects WHERE context=$1 AND lower(name)=lower($2)",
            &[&context, &name],
        )?
        .get(0);
    let result =
        json!({"project":real, "context":context,"created":created,"request_id":request_id});
    db::finish_command(&mut tx, request_id, &result)?;
    tx.commit()?;
    Ok(result)
}

fn priority(text: &str) -> Result<i16> {
    match text.to_ascii_uppercase().as_str() {
        "P1" | "1" => Ok(1),
        "P2" | "2" => Ok(2),
        "P3" | "3" => Ok(3),
        "P4" | "4" => Ok(4),
        _ => bail!("Use priority P1, P2, P3 or P4"),
    }
}

fn schedule(tx: &mut Transaction, text: &str) -> Result<Option<String>> {
    if !text.contains('T') {
        return Ok(date(text)?.map(str::to_owned));
    }
    let (when, zone) = text.split_once(' ').unwrap_or((text, ""));
    let instant = chrono::NaiveDateTime::parse_from_str(when, "%Y-%m-%dT%H:%M")
        .or_else(|_| chrono::NaiveDateTime::parse_from_str(when, "%Y-%m-%dT%H:%M:%S"))
        .context("Use YYYY-MM-DDTHH:MM and an optional time zone")?;
    let stamp = instant.format("%Y-%m-%dT%H:%M:%S").to_string();
    ensure!(
        when == stamp || when == &stamp[..16],
        "Use YYYY-MM-DDTHH:MM"
    );
    date(&stamp[..10])?;
    if zone.is_empty() {
        return Ok(Some(stamp));
    }
    ensure!(zone.len()<=64 && zone.bytes().all(|b|b.is_ascii_alphanumeric() || b"/_+-".contains(&b)) &&
        tx.query_opt("SELECT FROM pg_timezone_names WHERE name=$1 AND
            ((($2::text::timestamp AT TIME ZONE $1::text) AT TIME ZONE $1::text)=$2::text::timestamp)",
              &[&zone,&stamp])?.is_some(),"Use an existing local time and an IANA zone such as Europe/Berlin");
    Ok(Some(format!("{stamp} {zone}")))
}

pub(super) fn date(text: &str) -> Result<Option<&str>> {
    if matches!(text, "clear" | "none" | "-") {
        return Ok(None);
    }
    ensure!(
        text.len() == 10
            && !text.starts_with("0000")
            && text
                .parse::<chrono::NaiveDate>()
                .is_ok_and(|d| d.to_string() == text),
        "Use YYYY-MM-DD or clear"
    );
    Ok(Some(text))
}

#[cfg(test)]
mod tests {
    #[test]
    fn task_dates_and_priority_are_explicit() {
        assert_eq!(super::priority("p1").unwrap(), 1);
        assert!(super::priority("5").is_err());
        assert_eq!(super::date("2028-02-29").unwrap(), Some("2028-02-29"));
        assert_eq!(super::date("clear").unwrap(), None);
        for bad in ["", "0000-01-01", "2027-02-29", "2027-1-2", "tomorrow"] {
            assert!(super::date(bad).is_err());
        }
    }

    use super::*;

    #[test]
    fn numbered_checklist_edits_reject_invalid_positions() {
        let mut items = Vec::new();
        checklist(&mut items, "item", "First").unwrap();
        checklist(&mut items, "item", "Second").unwrap();
        for invalid in ["", "0", "3", "-1", "second"] {
            assert!(checklist(&mut items, "check", invalid).is_err());
            assert!(checklist(&mut items, "remove-item", invalid).is_err());
        }
        checklist(&mut items, "check", "2").unwrap();
        checklist(&mut items, "remove-item", "1").unwrap();
        assert_eq!(items.len(), 1);
        assert!(items[0].done);
        assert_eq!(items[0].text, "Second");
        checklist(&mut items, "check", "1").unwrap();
        assert!(!items[0].done);
    }
}
