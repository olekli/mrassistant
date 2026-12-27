//! Import an immutable baseline from the three TSV registers. The existing
//! writer stays in charge of its files. Subsequent mail is independent evidence.
use super::*;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Entry {
    kind: String,
    key: String,
    number: String,
    data: Value,
}

pub(super) fn import(
    client: &mut Client,
    rows: Vec<Entry>,
    finance_enabled: bool,
) -> Result<Value> {
    ensure!(
        !rows.is_empty() && rows.len() <= 25000,
        "Empty or oversized order register"
    );
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    ensure!(
        tx.query_opt(
            "SELECT 1 FROM pilot.live WHERE imported_at IS NOT NULL",
            &[]
        )?
        .is_some(),
        "Import mail first"
    );
    let context: String = tx
        .query_opt(
            "SELECT name FROM pilot.contexts WHERE ledger='orders' AND NOT archived",
            &[],
        )?
        .context("The order register requires an orders context")?
        .get(0);
    let mut inserted = 0;
    let mut linked = 0;
    for row in rows {
        ensure!(
            matches!(row.kind.as_str(), "order" | "return" | "document")
                && !row.key.is_empty()
                && row.key.len() <= 1024
                && row.data.is_object()
                && orders::reference(&row.number).as_ref() == Some(&row.number),
            "Invalid order register"
        );
        let source = row.data["source"]
            .as_str()
            .context("Missing order source")?;
        let n = tx.execute(
            "INSERT INTO pilot.register(kind,source_key,order_key,evidence) VALUES($1,$2,$3,$4)
            ON CONFLICT(kind,source_key) DO NOTHING",
            &[&row.kind, &row.key, &row.number, &row.data],
        )?;
        if n == 0 {
            ensure!(tx.query_opt("SELECT 1 FROM pilot.register WHERE kind=$1 AND source_key=$2 AND order_key=$3 AND evidence=$4",
                &[&row.kind,&row.key,&row.number,&row.data])?.is_some(),"Register already imported from another snapshot");
            continue;
        }
        inserted += 1;
        let ids = tx.query(
            "SELECT message_id,historical FROM pilot.sources WHERE external_id=$1 AND NOT suppressed",
            &[&source],
        )?;
        // Restore legacy order links only inside the frozen import boundary.
        // A late register must never relabel a newly filed delivery.
        if ids.len() == 1 && ids[0].get::<_, bool>(1) {
            let id: &str = ids[0].get(0);
            let membership = tx.query_opt(
                "UPDATE pilot.messages SET contexts=array_append(contexts,$2),revision=revision+1
                WHERE id=$1 AND NOT $2=ANY(contexts) AND disposition IS NULL AND revision=1
                RETURNING $2=ANY(contexts)",
                &[&id, &context],
            )?;
            if membership.is_some_and(|row| row.get::<_, bool>(0)) {
                linked += 1;
            }
        }
    }
    if inserted > 0 {
        orders::reconcile(&mut tx)?;
        if finance_enabled {
            finance::backfill(&mut tx)?;
        }
    }
    tx.commit()?;
    Ok(json!({"inserted":inserted,"added_membership":linked}))
}
