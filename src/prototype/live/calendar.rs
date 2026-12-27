//! Read-only CalDAV snapshots. A failed REPORT never erases a good snapshot.
use super::*;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Appointment {
    id: String,
    title: String,
    start: String,
    end: String,
    location: String,
    all_day: bool,
    free: bool,
}

pub(super) fn import(
    client: &mut Client,
    policies: &[Policy],
    context: &str,
    name: &str,
    events: Option<Vec<Appointment>>,
) -> Result<Value> {
    let mut tx = client.transaction()?;
    ensure!(
        db::context(&mut tx, context)?
            && !name.is_empty()
            && name.len() <= 128
            && !name.chars().any(char::is_control),
        "Invalid calendar"
    );
    let contexts = policies
        .iter()
        .filter(|p| p.calendar_source.as_deref().unwrap_or(&p.name) == context)
        .map(|p| p.name.as_str())
        .collect::<Vec<_>>();
    ensure!(
        contexts.contains(&context),
        "Choose a configured calendar source"
    );
    let calendar = if name == "default" {
        context.to_owned()
    } else {
        format!("{context} / {name}")
    };
    let result = store(&mut tx, &calendar, &contexts, events)?;
    tx.commit()?;
    Ok(result)
}

pub(super) fn store(
    tx: &mut Transaction,
    calendar: &str,
    contexts: &[&str],
    events: Option<Vec<Appointment>>,
) -> Result<Value> {
    tx.query_one("SELECT pg_advisory_xact_lock(18720003)", &[])?;
    let ok = events.is_some();
    tx.execute(
        "INSERT INTO pilot.calendars(name,contexts,writable,stale,last_success)
        VALUES($1,$2,false,NOT $3,CASE WHEN $3 THEN now() ELSE 'epoch'::timestamptz END)
        ON CONFLICT(name) DO UPDATE SET contexts=excluded.contexts,stale=excluded.stale,
        last_success=CASE WHEN excluded.stale THEN pilot.calendars.last_success ELSE now() END",
        &[&calendar, &contexts, &ok],
    )?;
    let Some(events) = events else {
        return Ok(json!(false));
    };
    // Drop only empty placeholders from failed initial reads of explicitly
    // shared collections. Never remove any calendar with prior appointments.
    tx.execute(
        "DELETE FROM pilot.calendars c WHERE c.name=ANY($1) AND c.name<>$2
        AND stale AND last_success='epoch' AND NOT writable
        AND NOT EXISTS (SELECT 1 FROM pilot.appointments a WHERE a.calendar=c.name)",
        &[&contexts, &calendar],
    )?;
    tx.execute(
        "DELETE FROM pilot.appointments WHERE calendar=$1 AND issue_id IS NULL",
        &[&calendar],
    )?;
    for event in &events {
        let start = chrono::NaiveDateTime::parse_from_str(&event.start, "%Y-%m-%dT%H:%M")?;
        let end = chrono::NaiveDateTime::parse_from_str(&event.end, "%Y-%m-%dT%H:%M")?;
        ensure!(
            start < end
                && !event.id.is_empty()
                && event.title.len() <= 2048
                && event.location.len() <= 2048,
            "Invalid event"
        );
        let id = format!("icloud-{}", digest(&(&calendar, &event.id))?);
        let kind = if event.free { "free" } else { "busy" };
        tx.execute(
            "INSERT INTO pilot.appointments(id,calendar,title,starts,ends,location,kind,all_day)
            VALUES($1,$2,$3,$4::text::timestamp,$5::text::timestamp,$6,$7,$8)",
            &[
                &id,
                &calendar,
                &event.title,
                &event.start,
                &event.end,
                &event.location,
                &kind,
                &event.all_day,
            ],
        )?;
    }
    Ok(json!(events.len()))
}
