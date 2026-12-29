//! Scope queries before projecting data. Shared calendar details require explicit opt-in.
use super::super::{agenda, orders, planning::PlanEdit, tasks};
use super::*;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Project {
    name: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Dates {
    from: String,
    until: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Correction {
    message_id: String,
    revision: i64,
    action: String,
    value: String,
    #[serde(default)]
    index: Option<i32>,
}

fn project(client: &mut Client, context: &str, filter: Option<&str>) -> Result<Value> {
    let projects=client.query("SELECT jsonb_build_object('name',p.name,'open',count(i.id) FILTER(WHERE NOT i.completed),
        'completed',count(i.id) FILTER(WHERE i.completed),
        'tasks',CASE WHEN $2::text IS NULL THEN NULL ELSE
            coalesce(jsonb_agg(jsonb_build_object('key','PILOT-'||i.number,'title',i.title,
                'revision',i.revision,'completed',i.completed) ORDER BY i.completed,i.deadline,i.priority,i.number)
                FILTER(WHERE i.id IS NOT NULL),'[]'::jsonb) END)
        FROM pilot.projects p LEFT JOIN pilot.issues i ON i.context=p.context AND i.project=p.name
            AND NOT i.external_origin AND i.merged_into IS NULL
        WHERE p.context=$1 AND ($2::text IS NULL OR lower(p.name)=lower($2))
        GROUP BY p.name ORDER BY p.name LIMIT 100",&[&context,&filter])?
        .into_iter().map(|r|r.get::<_,Value>(0)).collect::<Vec<_>>();
    Ok(json!({"projects":projects}))
}

fn calendar_range(dates: &Dates) -> Result<()> {
    let from = dates
        .from
        .parse::<chrono::NaiveDate>()
        .context("Use a valid local YYYY-MM-DD date for from")?;
    let until = dates
        .until
        .parse::<chrono::NaiveDate>()
        .context("Use a valid local YYYY-MM-DD date for until")?;
    let days = (until - from).num_days();
    ensure!(
        (1..=31).contains(&days),
        "Expected until to be 1–31 days after from, received {days} days. The end date is exclusive."
    );
    Ok(())
}

fn calendar(client: &mut Client, scope: &Scope, details: bool, dates: Dates) -> Result<Value> {
    calendar_range(&dates)?;
    let rows=client.query("SELECT jsonb_strip_nulls(jsonb_build_object(
        'calendar',CASE WHEN visibility THEN name END,'stale',stale,'writable',writable,
        'start',starts,'end',ends,'all_day',all_day,'kind',kind,'travel_minutes',travel,
        'id',CASE WHEN visibility THEN id END,'revision',CASE WHEN visibility THEN revision END,
        'title',CASE WHEN visibility THEN title END,'location',CASE WHEN visibility THEN location END))
        FROM (SELECT c.name,c.writable,c.stale,a.*,($4 AND (cardinality(c.contexts)=1 OR $5) AND
              ($6 OR NOT EXISTS(SELECT FROM pilot.contexts p WHERE p.name=ANY(c.contexts) AND p.gdpr_strict))) AS visibility
          FROM pilot.calendars c LEFT JOIN pilot.appointments a ON a.calendar=c.name AND
           a.starts<$3::text::date AND a.ends>$2::text::date AND ($4 OR a.kind NOT IN ('window','free'))
          WHERE $1=ANY(c.contexts)) slots ORDER BY starts,name LIMIT 501",
          &[&scope.context,&dates.from,&dates.until,&details,&scope.calendar_details,&(scope.provider=="vibe")])?;
    ensure!(
        rows.len() <= 500,
        "Calendar results exceeded 500 entries. Request fewer days at a time."
    );
    let entries = rows
        .into_iter()
        .map(|r| r.get::<_, Value>(0))
        .collect::<Vec<_>>();
    let complete = !entries.is_empty() && entries.iter().all(|e| e["stale"] == false);
    Ok(json!({"timezone":agenda::timezone(),"complete":complete,"entries":entries}))
}

fn ledger(client: &mut Client, context: &str, args: Value, detail: bool) -> Result<Value> {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Page {
        key: Option<String>,
        offset: Option<usize>,
    }
    let Page { key, offset } = serde_json::from_value(args)?;
    ensure!(
        detail == key.is_some() && (!detail || offset.is_none()),
        "Provide a ledger key for details"
    );
    let mut tx = client.transaction()?;
    let kind = tx
        .query_one(
            "SELECT ledger FROM pilot.contexts WHERE name=$1 AND NOT archived",
            &[&context],
        )?
        .get::<_, Option<String>>(0)
        .context("No ledger for this context")?;
    let mut items = Vec::new();
    if kind == "orders" {
        let valid=tx.query("SELECT m.id,m.revision FROM pilot.messages m JOIN pilot.sources s ON s.message_id=m.id
             WHERE $1=ANY(m.contexts) AND NOT s.suppressed AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')",
            &[&context])?.into_iter().map(|r|(r.get::<_,String>(0),r.get::<_,i64>(1))).collect::<BTreeMap<_,_>>();
        for order in orders::list(&mut tx)?.orders {
            if order.messages.is_empty()
                || !order.messages.iter().all(|id| valid.contains_key(id))
                || key.as_ref().is_some_and(|k| k != &order.key)
            {
                continue;
            }
            let value = if detail {
                let mut v = json!(order);
                v["messages"] = json!(
                    order
                        .messages
                        .iter()
                        .map(|id| json!({"message_id":id,"revision":valid[id]}))
                        .collect::<Vec<_>>()
                );
                v
            } else {
                json!({"key":order.key,"merchant":order.merchant,"amount":order.amount,
                          "delivery":order.delivery,"payment":order.payment,"refund":order.refund})
            };
            items.push(value);
        }
    } else {
        items=tx.query("SELECT jsonb_build_object('key',m.id||'#'||(d.n-1),'index',d.n-1,'message_id',m.id,
                 'revision',m.revision,'document',d.item)
            FROM pilot.messages m JOIN pilot.sources s ON s.message_id=m.id
            CROSS JOIN LATERAL jsonb_array_elements(m.finance_documents) WITH ORDINALITY AS d(item,n)
            WHERE $1=ANY(m.contexts) AND NOT s.suppressed AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
            AND ($2::text IS NULL OR m.id||'#'||(d.n-1)=$2) ORDER BY m.sent_at DESC,m.id,d.n",
            &[&context,&key])?.into_iter().map(|r|r.get::<_,Value>(0)).collect();
    }
    if detail {
        return Ok(json!({"ledger":kind,"total":items.len(),"items":items}));
    }
    Ok(ledger_page(&kind, items, offset))
}

fn ledger_page(kind: &str, items: Vec<Value>, offset: Option<usize>) -> Value {
    let offset = offset.unwrap_or_default();
    let count = items.len();
    let page = items.into_iter().skip(offset).take(30).collect::<Vec<_>>();
    let end = offset + page.len();
    json!({"ledger":kind,"total":count,"items":page,"next_offset":(end < count).then_some(end)})
}

pub(super) fn read(client: &mut Client, scope: &Scope, action: &str, args: Value) -> Result<Value> {
    match action {
        "project_list" if args == json!({}) => project(client, &scope.context, None),
        "project_read" => project(
            client,
            &scope.context,
            Some(&serde_json::from_value::<Project>(args)?.name),
        ),
        "calendar_availability" | "calendar_events" => calendar(
            client,
            scope,
            action == "calendar_events",
            serde_json::from_value(args)?,
        ),
        "scheduling_windows" if args == json!({}) => {
            let items=client.query("SELECT jsonb_build_object('key','PILOT-'||i.number,'revision',i.revision,'window',w.settings)
                FROM pilot.task_windows w JOIN pilot.issues i ON i.id=w.issue_id
                WHERE i.context=$1 AND NOT i.external_origin ORDER BY i.number",&[&scope.context])?
                .into_iter().map(|r|r.get::<_,Value>(0)).collect::<Vec<_>>();
            Ok(json!({"tasks":items,"timezone":agenda::timezone()}))
        }
        "ledger_list" | "ledger_read" => {
            ledger(client, &scope.context, args, action == "ledger_read")
        }
        _ => bail!("Invalid tool arguments"),
    }
}

fn plan(client: &mut Client, context: &str, id: Uuid, args: Value) -> Result<PlanEdit> {
    let mut edit: PlanEdit = serde_json::from_value(args)?;
    edit.request_id = id;
    ensure!(
        client
            .query_opt(
                "SELECT 1 FROM pilot.issues WHERE context=$1 AND number=$2 AND revision=$3
        AND NOT external_origin",
                &[&context, &tasks::number(&edit.key)?, &edit.revision]
            )?
            .is_some(),
        "Task unavailable or changed"
    );
    match edit.action.as_str() {
        "window" => {
            let w = edit
                .window
                .as_ref()
                .context("Provide window with mode and minutes")?;
            ensure!(edit.event.is_none(), "Omit event for a scheduling window");
            ensure!(
                (1..=1440).contains(&w.minutes),
                "Expected window.minutes to be 1–1440, received {}",
                w.minutes
            );
            for label in &w.names {
                ensure!(client.query_opt("SELECT 1 FROM pilot.appointments a JOIN pilot.calendars c ON c.name=a.calendar
                    WHERE a.kind='window' AND $1=ANY(c.contexts) AND lower(a.title)=lower($2) LIMIT 1",
                    &[&context,&label])?.is_some(),"Unknown scheduling window");
            }
        }
        "clear" => ensure!(
            edit.window.is_none() && edit.event.is_none(),
            "Unexpected window or appointment"
        ),
        "block" | "move" | "remove" => {
            let event = edit
                .event
                .as_ref()
                .context("Provide event with a writable calendar")?;
            ensure!(edit.window.is_none(), "Omit window for an appointment");
            ensure!(
                client
                    .query_opt(
                        "SELECT 1 FROM pilot.calendars
                WHERE name=$1 AND writable AND NOT stale AND $2=ANY(contexts)",
                        &[&event.calendar, &context]
                    )?
                    .is_some(),
                "This calendar is read only or unavailable"
            );
        }
        _ => bail!("Unknown scheduling change"),
    }
    Ok(edit)
}

pub(super) fn propose(
    client: &mut Client,
    scope: &Scope,
    action: &str,
    request: Uuid,
    args: Value,
) -> Result<Value> {
    let size = serde_json::to_vec(&args)?.len();
    ensure!(
        size <= 8192,
        "Expected at most 8192 UTF-8 bytes of arguments, received {size}"
    );
    let (kind, details) = match action {
        "calendar_propose" => (
            "calendar",
            json!(plan(client, &scope.context, request, args)?),
        ),
        "mail_backfill" => {
            let since = args["since"].as_str().context("Choose an archive date")?;
            crate::poll::parse_date(since)?;
            ensure!(
                args == json!({"since":since}),
                "Only specify an earlier date"
            );
            ("archive", args)
        }
        "ledger_propose" => {
            let correction: Correction = serde_json::from_value(args.clone())?;
            let mut tx = client.transaction()?;
            check_correction(&mut tx, &scope.context, &correction)?;
            ("ledger", args)
        }
        _ => bail!(DENIED),
    };
    let digest = hash(&serde_json::to_vec(&details)?);
    reviews::insert(client, scope.claim, request, kind, &digest, &details)
}

fn check_correction(tx: &mut postgres::Transaction, context: &str, c: &Correction) -> Result<()> {
    let kind:Option<String>=tx.query_opt("SELECT x.ledger FROM pilot.messages m JOIN pilot.sources s ON s.message_id=m.id
         JOIN pilot.contexts x ON x.name=$2 WHERE m.id=$1 AND $2=ANY(m.contexts) AND m.revision=$3
         AND NOT x.archived AND NOT s.suppressed AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
         FOR UPDATE OF m",&[&c.message_id,&context,&c.revision])?.context("Message unavailable or changed")?.get(0);
    match kind.as_deref() {
        Some("orders") => ensure!(
            matches!(
                c.action.as_str(),
                "link-order" | "unlink-order" | "reassign-order"
            ) && orders::reference(&c.value).is_some()
                && c.index.is_none(),
            "Use an order link action, set value to the order key and omit index"
        ),
        Some("invoices") => ensure!(
            c.action == "payment"
                && matches!(c.value.as_str(), "paid" | "due" | "pending" | "failed")
                && c.index.is_some_and(|i| (0..16).contains(&i)),
            "For payment use the invoice index from ledger_read (0–15) and a value of paid, due, pending or failed"
        ),
        _ => bail!("No ledger"),
    }
    Ok(())
}

pub(super) fn apply(
    client: &mut Client,
    context: &str,
    id: Uuid,
    kind: &str,
    details: Value,
    guard: Guard,
) -> Result<Value> {
    match kind {
        "archive" => {
            live::backfill::session(client, context, "mail_backfill", details, Some(guard))
        }
        "calendar" => {
            let change = plan(client, context, id, details)?;
            agenda::scoped_edit(client, &change, Some((context, guard)))
        }
        "ledger" => {
            let c: Correction = serde_json::from_value(details)?;
            let mut tx = client.transaction()?;
            tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
            guard.check(&mut tx)?;
            check_correction(&mut tx, context, &c)?;
            if let Some(index) = c.index {
                ensure!(
                    tx.execute(
                        "UPDATE pilot.messages SET finance_documents=jsonb_set(finance_documents,
                     ARRAY[$2::int::text,'payment'],to_jsonb($3::text)),revision=revision+1
                     WHERE id=$1 AND jsonb_array_length(finance_documents)>$2",
                        &[&c.message_id, &index, &c.value]
                    )? == 1,
                    "Document changed"
                );
            } else {
                orders::assign(&mut tx, &c.message_id, &c.action, Some(&c.value))?;
                tx.execute(
                    "UPDATE pilot.messages SET revision=revision+1 WHERE id=$1",
                    &[&c.message_id],
                )?;
            }
            tx.execute("UPDATE pilot.changes SET generation=generation+1", &[])?;
            tx.commit()?;
            Ok(json!({"updated":true}))
        }
        _ => bail!(DENIED),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn calendar_range_excludes_until_and_reports_boundaries() {
        let range = |until: &str| {
            calendar_range(&Dates {
                from: "2026-01-01".into(),
                until: until.into(),
            })
        };
        assert!(range("2026-01-02").is_ok());
        assert!(range("2026-02-01").is_ok());
        for date in ["2026-01-01", "2026-02-02"] {
            let error = range(date).unwrap_err().to_string();
            assert!(error.contains("1–31") && error.contains("exclusive"));
        }
        let error = range("sensitive").unwrap_err().to_string();
        assert!(error.contains("until") && !error.contains("sensitive"));
    }

    #[test]
    fn ledger_pages_expose_the_next_offset_until_the_last_item() {
        let page =
            |count, offset| ledger_page("orders", (0..count).map(Value::from).collect(), offset);
        assert_eq!(page(0, None)["next_offset"], Value::Null);
        assert_eq!(page(30, None)["next_offset"], Value::Null);
        let first = page(31, None);
        assert_eq!(first["items"].as_array().unwrap().len(), 30);
        assert_eq!(first["next_offset"], 30);
        let last = page(31, Some(30));
        assert_eq!(last["items"], json!([30]));
        assert_eq!(last["next_offset"], Value::Null);
        assert_eq!(page(31, Some(usize::MAX))["next_offset"], Value::Null);
    }
}
