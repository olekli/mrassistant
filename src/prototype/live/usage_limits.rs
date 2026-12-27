//! Optional daily dispatch gates for an operator-managed installation.
//! Receipts and limits are consulted under the same advisory lock as a claim.
//! A missing reply, ambiguous outcome or missing price blocks the affected
//! route across restarts. Acknowledgement never changes the original receipt.

use super::*;

const ENV: &str = "MRASSISTANT_DISPATCH_LIMITS";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Limits {
    broker: Option<Limit>,
    embeddings: Option<Limit>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Limit {
    calls: i64,
    daily_nanos: i64,
    reserve_nanos: i64,
    acknowledged: Vec<Uuid>,
    embedding_price: Option<i64>,
    revision: String,
}

fn load(embedding: bool) -> Result<Option<Limit>> {
    let v: Limits = serde_json::from_str(&std::env::var(ENV)?)?;
    let limit = if embedding { v.embeddings } else { v.broker };
    if let Some(l) = &limit {
        ensure!(
            (1..=100_000).contains(&l.calls)
                && (1..=1_000_000_000_000_000).contains(&l.daily_nanos)
                && (1..=l.daily_nanos).contains(&l.reserve_nanos)
                && !l.revision.is_empty()
                && l.revision.len() <= 64
                && l.acknowledged.len() <= 1024
                && (embedding == l.embedding_price.is_some())
                && l.embedding_price
                    .is_none_or(|n| (1..=1_000_000).contains(&n)),
            "Invalid inference limits"
        );
    }
    Ok(limit)
}

pub(super) fn estimate(tokens: Option<i64>) -> Result<(Option<i64>, Option<String>)> {
    if std::env::var_os(ENV).is_some()
        && let (Some(t), Some(l)) = (tokens, load(true)?)
    {
        let nanos = t
            .checked_mul(l.embedding_price.context("Missing price")?)
            .context("Invalid estimate")?;
        return Ok((Some(nanos), Some(l.revision)));
    }
    Ok((None, None))
}

pub(super) fn allowed(
    client: &mut impl GenericClient,
    embedding: bool,
    except: Uuid,
) -> Result<Option<&'static str>> {
    if std::env::var_os(ENV).is_none() {
        // Compatibility with a separately operated worker.
        return Ok(None);
    }
    let Some(l) = load(embedding)? else {
        return Ok(Some("paused"));
    };
    let row=client.query_one(
        "WITH usage AS (
           SELECT *, started_at >= date_trunc('day',now(),'UTC') AS today,
                outcome IN ('not_dispatched','rejected') AS no_charge
           FROM pilot.model_calls
           WHERE provider='mistral' AND (activity='mail_embed')=$1 AND id<>$2
        )
        SELECT
          count(*) FILTER(WHERE today),
          coalesce(sum(coalesce(estimated_cost_nanos,CASE WHEN no_charge THEN 0 ELSE $3::bigint END))
            FILTER(WHERE today),0) > $4::bigint,
          coalesce(bool_or((finished_at IS NULL OR outcome='unknown'
            OR (estimated_cost_nanos IS NULL AND no_charge IS NOT TRUE))
            AND id<>ALL($5::uuid[])),false)
        FROM usage",
        &[&embedding,&except,&l.reserve_nanos,&(l.daily_nanos-l.reserve_nanos),&l.acknowledged],
    )?;
    Ok(if row.get::<_, bool>(2) {
        Some("receipt_pending")
    } else if row.get::<_, i64>(0) >= l.calls || row.get::<_, bool>(1) {
        Some("budget")
    } else {
        None
    })
}

pub(super) fn check_model(tx: &mut Transaction<'_>, id: Uuid, policy: Option<&str>) -> Result<()> {
    if std::env::var_os(ENV).is_some() {
        ensure!(
            load(false)?.is_some_and(|l| Some(l.revision.as_str()) == policy)
                && allowed(tx, false, id)?.is_none(),
            "Background model calls suspended"
        );
    }
    Ok(())
}
