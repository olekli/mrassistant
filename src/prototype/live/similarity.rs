//! Same-sender trial. An example authorizes a bounded embedding workload,
//! never a mail disposition. No network request runs under the routing lock.
use super::*;
use crate::prototype::mail;

pub(in super::super) const THRESHOLD: f32 = 0.90;
const MODEL: &str = "mistral-embed";
const PREPARATION: &str = "mail-v1";
const DIMENSIONS: usize = 1024;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Finish {
    id: Uuid,
    vector: Option<Vec<f32>>,
    total_tokens: Option<i64>,
    problem: Option<String>,
}

fn normalize(mut v: Vec<f32>) -> Result<Vec<f32>> {
    ensure!(v.len() == DIMENSIONS, "Unexpected embedding width");
    let norm = v.iter().map(|&x| f64::from(x).powi(2)).sum::<f64>().sqrt();
    ensure!(norm.is_finite() && norm > 0., "Invalid embedding");
    for x in &mut v {
        *x = (f64::from(*x) / norm) as f32;
    }
    Ok(v)
}

fn cosine(a: &[f32], b: &[f32]) -> f32 {
    a.iter()
        .zip(b)
        .map(|(&x, &y)| f64::from(x) * f64::from(y))
        .sum::<f64>()
        .clamp(-1., 1.) as f32
}

// Re-score just the new message, or the sender's cached vectors when
// examples change. A match never becomes an example automatically.
fn score(tx: &mut Transaction, sender: &str, only: Option<&str>) -> Result<()> {
    let seeds = tx.query(
        "SELECT embedding FROM pilot.sources WHERE sender=$1 AND similar_example AND embedding IS NOT NULL",
        &[&sender],
    )?.into_iter().map(|r| r.get::<_,Vec<f32>>(0)).collect::<Vec<_>>();
    let mut ids = Vec::new();
    let mut scores = Vec::new();
    for row in tx.query(
        "SELECT message_id,embedding,similarity_score FROM pilot.sources
         WHERE sender=$1 AND embedding IS NOT NULL AND ($2::text IS NULL OR message_id=$2)",
        &[&sender, &only],
    )? {
        let v: Vec<f32> = row.get(1);
        let best = seeds.iter().map(|seed| cosine(&v, seed)).reduce(f32::max);
        if best != row.get::<_, Option<f32>>(2) {
            ids.push(row.get::<_, String>(0));
            scores.push(best);
        }
    }
    if !ids.is_empty() {
        tx.execute(
            "UPDATE pilot.sources s SET similarity_score=p.score
            FROM unnest($1::text[], $2::real[]) AS p(id,score) WHERE s.message_id=p.id",
            &[&ids, &scores],
        )?;
    }
    Ok(())
}

fn forget(tx: &mut Transaction, sender: &str) -> Result<()> {
    tx.execute(
        "UPDATE pilot.sources SET similar_example=false,embedding=NULL,
        embedding_attempt=NULL,embedding_retry=NULL,embedding_tries=0,similarity_score=NULL
        WHERE sender=$1 AND (similar_example OR embedding_attempt IS NOT NULL)",
        &[&sender],
    )?;
    Ok(())
}

// Revoke cached evidence on suppression and on moves into strict contexts.
// Detaching the lease prevents a late result from restoring a revoked rule.
pub(super) fn cleanup(tx: &mut Transaction) -> Result<()> {
    let removed = tx.query(
        "UPDATE pilot.sources s SET similar_example=false,embedding=NULL,
            embedding_attempt=NULL,embedding_retry=NULL,embedding_tries=0,similarity_score=NULL
         FROM pilot.messages m WHERE s.message_id=m.id AND (s.similar_example OR s.embedding_attempt IS NOT NULL)
            AND (s.suppressed OR pilot.strict_contexts(m.contexts) OR s.fingerprint<>m.fingerprint)
         RETURNING s.sender", &[])?;
    for sender in removed
        .iter()
        .map(|r| r.get::<_, &str>(0))
        .collect::<std::collections::BTreeSet<_>>()
    {
        if tx
            .query_opt(
                "SELECT 1 FROM pilot.sources WHERE sender=$1 AND similar_example LIMIT 1",
                &[&sender],
            )?
            .is_none()
        {
            forget(tx, sender)?;
        } else {
            score(tx, sender, None)?;
        }
    }
    Ok(())
}

pub(in super::super) fn review(tx: &mut Transaction, msg: &Incoming, action: &str) -> Result<()> {
    let sender = mail::mailbox(&msg.from).context("Choose mail with a single From address")?;
    let row = tx.query_opt(
        "SELECT s.similar_example,coalesce(s.similarity_score >= $3,false),s.embedding IS NOT NULL,
            coalesce(l.similarity_checked>now()-interval '90 seconds',false),pilot.strict_contexts(m.contexts)
         FROM pilot.sources s JOIN pilot.messages m ON m.id=s.message_id CROSS JOIN pilot.live l
         WHERE s.uid IS NOT NULL AND s.message_id=$1 AND s.sender=$2 AND s.routed AND NOT s.suppressed AND s.fingerprint=m.fingerprint",
        &[&msg.id,&sender,&THRESHOLD])?.context("Choose a live mail source")?;
    let example: bool = row.get(0);
    if action == "unignore-similar" {
        ensure!(
            example || row.get::<_, bool>(1),
            "No example or match on this message"
        );
        return forget(tx, &sender);
    }
    ensure!(
        !row.get::<_, bool>(4),
        "Similarity unavailable in strict contexts"
    );
    ensure!(row.get::<_, bool>(3), "Similarity worker unavailable");
    ensure!(!example, "Message is already a trial example");
    // A pending candidate can be promoted without paying for a second
    // request. Only restart retries when opting in after a terminal failure.
    tx.execute(
        "UPDATE pilot.sources SET similar_example=true,
            embedding_retry=nullif(embedding_retry,'infinity'),
            embedding_tries=CASE WHEN embedding_retry='infinity' THEN 0 ELSE embedding_tries END
         WHERE message_id=$1",
        &[&msg.id],
    )?;
    if row.get::<_, bool>(2) {
        score(tx, &sender, None)?;
    }
    Ok(())
}

pub(super) fn next(
    client: &mut Client,
    policies: &[Policy],
    model: &str,
    preparation: &str,
) -> Result<Value> {
    ensure!(
        model == MODEL && preparation == PREPARATION,
        "Unknown embedding profile"
    );
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    if usage_limits::allowed(&mut tx, true, Uuid::nil())?.is_some() {
        tx.commit()?;
        return Ok(Value::Null);
    }
    // Wake open readers once when the worker becomes available.
    tx.execute("UPDATE pilot.changes SET generation=generation+1 WHERE EXISTS (
        SELECT FROM pilot.live WHERE similarity_checked IS NULL OR similarity_checked<=now()-interval '90 seconds')", &[])?;
    tx.execute("UPDATE pilot.live SET similarity_checked=now()", &[])?;
    // Recover crashed workers without submitting the same message indefinitely.
    tx.execute(
        "UPDATE pilot.sources SET embedding_retry='infinity'
        WHERE embedding_tries>=3 AND embedding IS NULL AND embedding_retry<=now()",
        &[],
    )?;
    let triage: Vec<_> = policies
        .iter()
        .filter(|p| p.triage)
        .map(|p| p.name.as_str())
        .collect();
    let row = tx.query_opt(
        "WITH enrolled AS MATERIALIZED (
            SELECT e.sender,bool_or(e.embedding IS NOT NULL) AS ready
            FROM pilot.sources e JOIN pilot.messages em ON em.id=e.message_id
            WHERE e.similar_example AND NOT e.suppressed AND NOT pilot.strict_contexts(em.contexts)
            GROUP BY e.sender)
         SELECT s.message_id,s.local_key,s.fingerprint,
            CASE WHEN cardinality(m.contexts)=1 THEN m.contexts[1] END
         FROM enrolled e JOIN pilot.sources s USING(sender) JOIN pilot.messages m ON m.id=s.message_id
         WHERE s.uid IS NOT NULL AND s.routed AND NOT s.suppressed AND s.fingerprint=m.fingerprint
            AND s.embedding IS NULL AND (s.embedding_retry IS NULL OR s.embedding_retry<=now())
            AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
            AND NOT pilot.strict_contexts(m.contexts)
            AND (s.similar_example OR (e.ready AND NOT s.archive_only AND m.issue_id IS NULL
                AND NOT (m.headers->>'seen')::boolean
                AND EXISTS (SELECT FROM unnest(m.contexts) c WHERE c=ANY($1) AND NOT c=ANY(m.reviewed_contexts))))
         ORDER BY s.similar_example DESC,s.indexed_at DESC,s.message_id LIMIT 1",
        &[&triage])?;
    let job = if let Some(row) = row {
        let id = Uuid::new_v4();
        let context: Option<&str> = row.get(3);
        tx.execute("INSERT INTO pilot.model_calls(id,activity,provider,items,context,requested_model,policy_revision)
            VALUES($1,'mail_embed','mistral',1,$2,$3,$4)",&[&id,&context,&MODEL,&PREPARATION])?;
        tx.execute(
            "UPDATE pilot.sources SET embedding_attempt=$2,embedding_tries=embedding_tries+1,
            embedding_retry=now()+interval '2 minutes' WHERE message_id=$1",
            &[&row.get::<_, &str>(0), &id],
        )?;
        json!({"id":id,"key":row.get::<_,&str>(1),"fingerprint":row.get::<_,&str>(2)})
    } else {
        Value::Null
    };
    tx.commit()?;
    Ok(job)
}

pub(super) fn finish(client: &mut Client, result: Finish) -> Result<Value> {
    let Finish {
        id,
        vector,
        total_tokens,
        problem,
    } = result;
    let vector = vector.map(normalize).transpose()?;
    let ok = vector.is_some();
    let outcome = match problem.as_deref() {
        None if ok && total_tokens.is_some_and(|t| t > 0) => "completed",
        Some("empty" | "source") if !ok => "not_dispatched",
        Some("invalid") if !ok => "invalid_output",
        Some("throttled") if !ok => "rejected",
        Some("provider") if !ok => "unknown",
        _ => anyhow::bail!("Invalid embedding receipt"),
    };
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    let (price, revision) = usage_limits::estimate(total_tokens)?;
    // Always retain metering, even if the user revoked the trial mid-request.
    let updated = tx.execute(
        "UPDATE pilot.model_calls SET finished_at=now(),ok=$2,input_tokens=$3,total_tokens=$3,
            output_tokens=CASE WHEN $3::bigint IS NOT NULL THEN 0 END,
            model=CASE WHEN $3 IS NOT NULL THEN requested_model END,outcome=$4,error_code=$5,
            estimated_cost_nanos=$6,price_revision=$7,
            elapsed_ms=greatest(0,extract(epoch FROM now()-started_at)*1000)::integer
         WHERE id=$1 AND activity='mail_embed' AND finished_at IS NULL",
        &[
            &id,
            &ok,
            &total_tokens,
            &outcome,
            &problem,
            &price,
            &revision,
        ],
    )?;
    if updated == 0 {
        ensure!(
            tx.query_opt(
                "SELECT 1 FROM pilot.model_calls WHERE id=$1 AND activity='mail_embed'
            AND (ok,total_tokens,error_code) IS NOT DISTINCT FROM ($2,$3,$4)",
                &[&id, &ok, &total_tokens, &problem]
            )?
            .is_some(),
            "Unknown or conflicting receipt"
        );
        return Ok(json!(true));
    }
    let applied = tx.query_opt(
        "UPDATE pilot.sources s SET embedding=$2,embedding_retry=CASE
            WHEN $2::real[] IS NOT NULL THEN NULL
            WHEN s.embedding_tries>=3 OR $3::text IN ('empty','source','invalid') THEN 'infinity'::timestamptz
            ELSE now()+s.embedding_tries*interval '1 minute' END
         FROM pilot.messages m WHERE s.embedding_attempt=$1 AND m.id=s.message_id
            AND s.fingerprint=m.fingerprint AND NOT s.suppressed AND NOT pilot.strict_contexts(m.contexts)
            AND EXISTS (SELECT FROM pilot.sources e WHERE e.sender=s.sender AND e.similar_example)
         RETURNING s.sender,s.message_id,s.similar_example",
        &[&id, &vector, &problem],
    )?;
    if let Some(row) = applied
        && ok
    {
        let only = (!row.get::<_, bool>(2)).then(|| row.get::<_, &str>(1));
        score(&mut tx, row.get(0), only)?;
    }
    tx.commit()?;
    Ok(json!(true))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn cosine_is_scale_independent_and_rejects_bad_vectors() {
        let mut v = vec![0.; DIMENSIONS];
        assert!(normalize(v.clone()).is_err());
        assert!(normalize(vec![1.]).is_err());
        v[0] = f32::INFINITY;
        assert!(normalize(v.clone()).is_err());
        v[0] = 3.;
        let a = normalize(v.clone()).unwrap();
        v[0] = 4.;
        v[1] = 1.;
        assert!(cosine(&a, &normalize(v.clone()).unwrap()) > THRESHOLD);
        v[0] = -4.;
        assert!(cosine(&a, &normalize(v).unwrap()) < THRESHOLD);
    }
}
