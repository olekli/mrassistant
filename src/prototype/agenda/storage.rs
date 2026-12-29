//! Local trial calendars only. A single transaction serializes availability
//! checks across every context and commits the command receipt with the edit.
use super::super::{db, tasks};
use super::*;
use anyhow::bail;
use postgres::{Client, Transaction};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use uuid::Uuid;

pub(super) fn clock(tx: &mut Transaction) -> Result<Planning> {
    let timezone = super::timezone();
    let now: String = tx
        .query_one(
            "SELECT to_char(statement_timestamp() AT TIME ZONE $1::text,'YYYY-MM-DD\"T\"HH24:MI')",
            &[&timezone],
        )?
        .get(0);
    Ok(Planning {
        today: now[..10].to_string(),
        now,
        timezone,
        ..Default::default()
    })
}

pub(in super::super) fn list(tx: &mut Transaction) -> Result<Planning> {
    let mut plan = clock(tx)?;
    for row in tx.query(
        "SELECT name,contexts,writable,stale,
                to_char(last_success AT TIME ZONE $1::text,'YYYY-MM-DD\"T\"HH24:MI'),sample_origin::text
         FROM pilot.calendars ORDER BY cardinality(contexts),name",
        &[&plan.timezone],
    )? {
        plan.calendars.push(Calendar {
            name: row.get(0),
            contexts: row.get(1),
            writable: row.get(2),
            stale: row.get(3),
            last_success: row.get(4),
        });
        if let Some(origin) = row.get::<_, Option<String>>(5) {
            fixtures::recurrences(&mut plan, origin.parse()?)?;
        }
    }
    for row in tx.query(
        "SELECT a.id,a.title,a.calendar,to_char(a.starts,'YYYY-MM-DD\"T\"HH24:MI'),
                to_char(a.ends,'YYYY-MM-DD\"T\"HH24:MI'),a.location,a.kind,
                'PILOT-' || i.number,a.travel,a.all_day,a.recurring,a.revision
         FROM pilot.appointments a LEFT JOIN pilot.issues i ON a.issue_id=i.id",
        &[],
    )? {
        plan.events.push(Event {
            id: row.get(0),
            title: row.get(1),
            calendar: row.get(2),
            start: row.get(3),
            end: row.get(4),
            location: row.get(5),
            kind: row.get(6),
            task: row.get(7),
            travel: row.get(8),
            all_day: row.get(9),
            recurring: row.get(10),
            revision: row.get(11),
        });
    }
    plan.events
        .sort_by(|a, b| (&a.start, &a.id).cmp(&(&b.start, &b.id)));
    for row in tx.query(
        "SELECT 'PILOT-' || i.number,w.settings FROM pilot.task_windows w
         JOIN pilot.issues i ON w.issue_id=i.id",
        &[],
    )? {
        plan.windows
            .insert(row.get(0), serde_json::from_value(row.get(1))?);
    }
    Ok(plan)
}

fn validate_window(plan: &Planning, window: &Window) -> Result<()> {
    ensure!((1..=1440).contains(&window.minutes), "Use 1–1440 minutes");
    let from = window
        .from
        .as_deref()
        .map(|s| bound(s, false).context("Invalid earliest start"))
        .transpose()?;
    let until = window
        .until
        .as_deref()
        .map(|s| bound(s, true).context("Invalid latest finish"))
        .transpose()?;
    ensure!(
        !matches!((from,until), (Some(a),Some(b)) if a >= b),
        "Window must finish after its start"
    );
    match window.mode.as_str() {
        "once" => ensure!(
            from.is_some() && until.is_some() && window.names.is_empty(),
            "A one-off window requires both bounds and no names"
        ),
        "only" | "prefer" => {
            ensure!(!window.names.is_empty(), "Choose a scheduling window");
            let mut names = std::collections::BTreeSet::new();
            for name in &window.names {
                ensure!(
                    plan.events
                        .iter()
                        .any(|e| e.kind == "window" && e.title.eq_ignore_ascii_case(name)),
                    "Choose an existing scheduling window"
                );
                ensure!(
                    names.insert(name.to_ascii_lowercase()),
                    "Duplicate window name"
                );
            }
        }
        _ => bail!("Choose only, prefer or once"),
    }
    Ok(())
}

fn reservation(
    tx: &mut Transaction,
    plan: &Planning,
    task: &Todo,
    issue: Uuid,
    edit: &PlanEdit,
) -> Result<Event> {
    let candidate = edit.event.as_ref().context("Select a reservation")?;
    let mut event = if edit.action == "block" {
        Event {
            id: edit.request_id.to_string(),
            kind: "block".into(),
            task: Some(task.key.clone()),
            revision: 1,
            ..Default::default()
        }
    } else {
        let current = plan
            .events
            .iter()
            .find(|e| {
                e.id == candidate.id
                    && e.kind == "block"
                    && e.task.as_ref() == Some(&task.key)
                    && e.revision == candidate.revision
            })
            .context("Reservation changed. Refresh before editing")?;
        if edit.action == "remove" {
            tx.execute("DELETE FROM pilot.appointments WHERE id=$1", &[&current.id])?;
            return Ok(current.clone());
        }
        Event {
            revision: current.revision + 1,
            ..current.clone()
        }
    };
    event.title = candidate.title.trim().to_owned();
    ensure!(
        (1..=350).contains(&event.title.chars().count())
            && !event.title.chars().any(char::is_control),
        "Use a one-line title of 1–350 characters"
    );
    event.calendar.clone_from(&candidate.calendar);
    event.start.clone_from(&candidate.start);
    event.end.clone_from(&candidate.end);
    let moving = edit.action == "move";
    fits(plan, task, &event, moving.then_some(&event.id))?;
    // The local-minute protocol cannot identify a side of a daylight
    // saving fold. Fail closed on ambiguous or nonexistent reservations.
    let valid: bool = tx
        .query_one(
            "WITH bounds AS (SELECT $1::text::timestamp a,$2::text::timestamp b,$3::text z)
         SELECT a=(a AT TIME ZONE z) AT TIME ZONE z AND b=(b AT TIME ZONE z) AT TIME ZONE z
            AND (b AT TIME ZONE z)-(a AT TIME ZONE z)=b-a
            AND ((a AT TIME ZONE z)-interval '1 hour') AT TIME ZONE z <> a
         FROM bounds",
            &[&event.start, &event.end, &plan.timezone],
        )?
        .get(0);
    ensure!(
        valid,
        "Choose a block outside the daylight saving time change"
    );
    if moving {
        tx.execute(
            "UPDATE pilot.appointments SET calendar=$2,title=$3,
                 starts=$4::text::timestamp,ends=$5::text::timestamp,revision=revision+1 WHERE id=$1",
            &[&event.id,&event.calendar,&event.title,&event.start,&event.end],
        )?;
    } else {
        tx.execute(
            "INSERT INTO pilot.appointments(id,calendar,title,starts,ends,kind,issue_id)
             VALUES ($1,$2,$3,$4::text::timestamp,$5::text::timestamp,'block',$6)",
            &[
                &event.id,
                &event.calendar,
                &event.title,
                &event.start,
                &event.end,
                &issue,
            ],
        )?;
    }
    Ok(event)
}

pub(in super::super) fn edit(client: &mut Client, edit: &PlanEdit) -> Result<Value> {
    scoped_edit(client, edit, None)
}

pub(in super::super) fn scoped_edit(
    client: &mut Client,
    edit: &PlanEdit,
    scope: Option<(&str, super::super::sessions::Guard)>,
) -> Result<Value> {
    let digest = format!("{:x}", Sha256::digest(serde_json::to_vec(edit)?));
    let mut tx = client.transaction()?;
    if let Some((_, guard)) = scope {
        guard.check(&mut tx)?;
    }
    if let Some(receipt) = db::begin_command(&mut tx, edit.request_id, &digest)? {
        return Ok(receipt);
    }
    // One user owns all calendars. Block competing edits, including a new
    // row for a different task, until the fresh check and write commit.
    tx.batch_execute("LOCK TABLE pilot.calendars,pilot.appointments IN SHARE ROW EXCLUSIVE MODE")?;
    let row = tx
        .query_opt(
            "SELECT id,revision,context,external_origin FROM pilot.issues WHERE number=$1 AND merged_into IS NULL FOR UPDATE",
            &[&tasks::number(&edit.key)?],
        )?
        .context("Unknown task")?;
    let id: Uuid = row.get(0);
    if let Some((context, _)) = scope {
        ensure!(
            row.get::<_, &str>(2) == context && !row.get::<_, bool>(3),
            "Task moved outside this context"
        );
        if let Some(candidate) = &edit.event {
            ensure!(
                tx.query_opt(
                    "SELECT 1 FROM pilot.calendars
                WHERE name=$1 AND writable AND NOT stale AND $2=ANY(contexts)",
                    &[&candidate.calendar, &context]
                )?
                .is_some(),
                "Calendar unavailable"
            );
            if matches!(edit.action.as_str(), "move" | "remove") {
                ensure!(
                    tx.query_opt(
                        "SELECT 1 FROM pilot.appointments a
                    JOIN pilot.calendars c ON a.calendar=c.name
                    WHERE a.id=$1 AND a.issue_id=$2 AND a.kind='block'
                    AND c.writable AND NOT c.stale AND $3=ANY(c.contexts)
                    AND ($4 OR c.name=$5)",
                        &[
                            &candidate.id,
                            &id,
                            &context,
                            &(edit.action == "move"),
                            &candidate.calendar
                        ]
                    )?
                    .is_some(),
                    "Original reservation unavailable"
                );
            }
        }
    }
    ensure!(
        edit.revision == row.get::<_, i64>(1),
        "Task changed. Refresh before editing"
    );
    let mut result =
        json!({"request_id": edit.request_id, "action": edit.action, "issue": edit.key});
    match edit.action.as_str() {
        "window" => {
            let window = edit.window.as_ref().context("Choose a scheduling window")?;
            validate_window(&list(&mut tx)?, window)?;
            tx.execute(
                "INSERT INTO pilot.task_windows(issue_id,settings) VALUES ($1,$2)
                 ON CONFLICT (issue_id) DO UPDATE SET settings=excluded.settings",
                &[&id, &json!(window)],
            )?;
        }
        "clear" => {
            tx.execute("DELETE FROM pilot.task_windows WHERE issue_id=$1", &[&id])?;
        }
        "block" | "move" | "remove" => {
            let task = tasks::list(&mut tx)?
                .into_iter()
                .find(|t| t.key == edit.key)
                .context("Unknown task")?;
            let plan = list(&mut tx)?;
            result["event"] = json!(reservation(&mut tx, &plan, &task, id, edit)?);
        }
        _ => bail!("Unknown planning command"),
    }
    // The existing task trigger advances the revision without changing any
    // of the provider's dates, status or work queue.
    tx.execute(
        "UPDATE pilot.issues SET revision=revision+1 WHERE id=$1",
        &[&id],
    )?;
    db::finish_command(&mut tx, edit.request_id, &result)?;
    tx.commit()?;
    Ok(result)
}
