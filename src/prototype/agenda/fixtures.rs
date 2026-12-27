//! Synthetic trial only. Daily wall times keep their local hour through
//! timezone changes. Occurrence identities use the original series date.
use super::*;
use chrono::{Datelike, Weekday};
use postgres::Client;
use serde_json::{Value, json};

pub(super) fn recurrences(plan: &mut Planning, origin: NaiveDate) -> Result<()> {
    let today = plan.today.parse::<NaiveDate>()?;
    for offset in -7..84 {
        let day = today + Duration::days(offset);
        let mut occurrence = |name: &str, calendar: &str, kind: &str, start: &str, end: &str| {
            plan.events.push(Event {
                id: format!("sample-{name}-{day}"),
                title: name.into(),
                calendar: calendar.into(),
                start: format!("{day}T{start}"),
                end: format!("{day}T{end}"),
                kind: kind.into(),
                recurring: true,
                revision: 1,
                ..Default::default()
            });
        };
        if !matches!(day.weekday(), Weekday::Sat | Weekday::Sun) {
            occurrence("Calls", "Availability", "window", "09:00", "12:00");
            occurrence("Deep Work", "Availability", "window", "13:00", "17:00");
        }
        occurrence("Errands", "Availability", "window", "16:00", "18:00");
        // One shared series. The second meeting moves, the third is cancelled.
        let delta = (day - origin).num_days();
        if delta >= 0 && delta % 7 == 0 && delta != 14 {
            let (start, end) = if delta == 7 {
                ("14:15", "15:00")
            } else {
                ("13:15", "14:00")
            };
            occurrence("Print review", "Shared", "busy", start, end);
        }
    }
    Ok(())
}

pub(in super::super) fn samples(client: &mut Client) -> Result<Value> {
    let mut tx = client.transaction()?;
    tx.batch_execute("LOCK TABLE pilot.calendars,pilot.appointments IN SHARE ROW EXCLUSIVE MODE")?;
    let day = storage::clock(&mut tx)?.today;
    let added = tx.execute(
        "INSERT INTO pilot.calendars(name,contexts,writable,sample_origin) VALUES
         ('Shared','{pilot,studio}',true,NULL),
         ('Availability','{pilot,studio,personal,bestellungen}',false,$1::text::date)
         ON CONFLICT DO NOTHING",
        &[&day],
    )?;
    if added == 0 {
        return Ok(json!({"calendars_added":0,"windows_added":0,"today":day}));
    }
    tx.execute(
        "WITH anchor AS (SELECT $1::text::date d),
              days AS (SELECT d, d + CASE extract(isodow FROM d)
                    WHEN 6 THEN 2 WHEN 7 THEN 1 ELSE 0 END weekday FROM anchor)
         INSERT INTO pilot.appointments(id,calendar,title,starts,ends,kind,travel,all_day,location)
         SELECT e.* FROM days, LATERAL (VALUES
              ('sample-school','Household','School holiday',
                d-1+time '00:00',d+2+time '00:00','free',0,true,''),
              ('sample-supplier','Work','Supplier meeting',
                weekday+time '09:30',weekday+time '10:15','busy',15,false,'Mill Steps'),
              ('sample-blocked','Availability','BLOCKED',
                weekday+time '11:15',weekday+time '12:00','blocked',0,false,''),
              ('sample-library','Household','Library pickup',
                d+time '17:00',d+time '17:30','busy',0,false,'Main library'),
              ('sample-gallery','Studio','Gallery walkthrough',
                d+1+time '14:00',d+1+time '15:00','busy',0,false,'Gallery 2'),
              ('sample-frame','Shared','Frame loan pickup',
                d+1+time '14:45',d+1+time '15:30','busy',0,false,'East entrance'),
              ('sample-rehearsal','Work','Venue rehearsal',
                d+2+time '13:00',d+2+time '14:30','busy',0,false,'Workshop'),
              ('sample-parcel','Orders','Parcel delivery',
                d+3+time '15:00',d+3+time '16:00','busy',0,false,'Home')
         ) AS e ON CONFLICT DO NOTHING",
        &[&day],
    )?;
    // Only the original task created with the historical review qualifies.
    // Exclude reassigned correspondence, custom tasks and Todoist work.
    let changed = tx.execute(
        "WITH samples(slug,due,planned,at_time,mode,label) AS (VALUES
            ('winter-proof',0,0,'15:00','only','Deep Work'),
            ('werkstattabend',-1,-1,'10:30',NULL,NULL),
            ('press-bearing',9,4,'09:00','prefer','Deep Work'),
            ('reader-interviews',NULL,NULL,NULL,'only','Calls'),
            ('swap-stamps',NULL,-1,'14:00',NULL,NULL),
            ('loan-certificate',1,7,'11:00',NULL,NULL)),
         changed AS (
            UPDATE pilot.issues i SET deadline=$1::text::date + s.due,
                scheduled=($1::text::date + s.planned)::text || 'T' || s.at_time || ':00'
            FROM samples s JOIN pilot.messages m ON m.id='sample-' || s.slug || '-1@pilot.example'
            WHERE m.issue_id=i.id AND i.created_at=m.reviewed_at
              AND i.remote_id IS NULL AND NOT i.completed
              AND NOT EXISTS (SELECT 1 FROM pilot.outbox o WHERE o.issue_id=i.id)
            RETURNING i.id,s.mode,s.label)
         INSERT INTO pilot.task_windows(issue_id,settings)
         SELECT id,jsonb_build_object('mode',mode,'names',jsonb_build_array(label),'minutes',45)
         FROM changed WHERE mode IS NOT NULL ON CONFLICT DO NOTHING",
        &[&day],
    )?;
    tx.commit()?;
    Ok(json!({"calendars_added":added,"windows_added":changed,"today":day}))
}
