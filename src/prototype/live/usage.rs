//! Durable, idempotent usage receipts. Only the local worker may open an
//! attempt. Work bindings stay on queue rows and never reach the provider.
use super::*;
use std::collections::BTreeMap;

pub(super) const ACTIVITIES: [&str; 7] = [
    "mail_classify",
    "mail_summary",
    "order_extract",
    "thread_summary",
    "task_update",
    "project_assign",
    "reply_draft",
];

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Route {
    provider: String,
    region: String,
    model: String,
    effort: String,
    policy_revision: String,
    #[serde(default, rename = "gdpr-strict")]
    gdpr_strict: bool,
}

impl Route {
    fn check(&self) -> Result<()> {
        ensure!(
            self.provider == "mistral"
                && self.region == "eu"
                && matches!(
                    (self.model.as_str(), self.effort.as_str()),
                    ("mistral-large-4-0", "low" | "medium" | "high")
                        | ("mistral-medium-3-5" | "mistral-small-2603", "none" | "high")
                ),
            "Unsupported broker route"
        );
        Ok(())
    }
}

#[derive(Clone, Copy, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Counters {
    input_tokens: i64,
    cached_input_tokens: Option<i64>,
    cache_write_input_tokens: Option<i64>,
    output_tokens: i64,
    reasoning_output_tokens: Option<i64>,
    total_tokens: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Start {
    id: Uuid,
    activity: String,
    context: Option<String>,
    items: i32,
    route: Option<Route>,
    #[serde(default, rename = "gdpr-strict")]
    gdpr_strict: bool,
    #[serde(default)]
    targets: Vec<jobs::Target>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Finish {
    id: Uuid,
    model: Option<String>,
    ok: bool,
    usage: Option<Counters>,
    route: Option<Route>,
    outcome: Option<String>,
    error_code: Option<String>,
    price_revision: Option<String>,
    estimated_cost_nanos: Option<i64>,
    elapsed_ms: Option<i32>,
}

pub(super) fn start(client: &mut Client, request: Start, policies: &[Policy]) -> Result<Value> {
    let Start {
        id,
        activity,
        context,
        items,
        route,
        gdpr_strict,
        targets,
    } = request;
    ensure!(
        !id.is_nil() && (1..=8).contains(&items),
        "Invalid model call"
    );
    ensure!(
        targets.len() == items as usize
            && targets
                .iter()
                .enumerate()
                .all(|(i, target)| { !targets[..i].iter().any(|t| t.identity == target.identity) }),
        "Missing or duplicate work"
    );
    // The reported context is for accounting and may be absent on a batch.
    // Check each actual input again under the transaction lock below.
    if gdpr_strict {
        ensure!(
            route.as_ref().is_some_and(|r| r.gdpr_strict),
            "Strict route required"
        );
    } else {
        ensure!(
            activity != "mail_classify"
                && context
                    .as_ref()
                    .is_none_or(|name| policies.iter().any(|p| p.name == *name && !p.gdpr_strict)),
            "Strict inference required"
        );
    }
    if let Some(r) = &route {
        r.check()?;
        ensure!(
            id.get_version_num() == 4 && id.get_variant() == uuid::Variant::RFC4122,
            "Invalid broker attempt"
        );
    }
    let r = route.as_ref();
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    let fields: &[&(dyn postgres::types::ToSql + Sync)] = &[
        &id,
        &activity,
        &context,
        &items,
        &r.map_or("codex", |r| r.provider.as_str()),
        &r.map(|r| &r.region),
        &r.map(|r| &r.model),
        &r.map(|r| &r.effort),
        &r.map(|r| &r.policy_revision),
        &gdpr_strict,
    ];
    let inserted = tx.execute(
        "INSERT INTO pilot.model_calls
        (id,activity,context,items,provider,region,requested_model,effort,policy_revision,gdpr_strict)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) ON CONFLICT (id) DO NOTHING",
        fields,
    )?;
    if inserted == 1 {
        usage_limits::check_model(&mut tx, id, r.map(|route| route.policy_revision.as_str()))?;
    }
    if inserted == 0 {
        ensure!(
            tx.query_opt(
                "SELECT 1 FROM pilot.model_calls WHERE id=$1 AND finished_at IS NULL
            AND (activity,context,items,provider,region,requested_model,effort,policy_revision,gdpr_strict)
            IS NOT DISTINCT FROM ($2,$3,$4,$5,$6,$7,$8,$9,$10)",
                fields
            )?
            .is_some(),
            "Conflicting model call"
        );
    }
    for target in &targets {
        if activity == "mail_classify"
            && let Some(lease) = target.digest.as_deref()
        {
            backfill::bind(
                &mut tx,
                id,
                context.as_deref().context("Missing archive context")?,
                &target.identity,
                target.revision,
                lease,
                inserted == 0,
            )?;
            continue;
        }
        jobs::bind(
            &mut tx,
            id,
            &activity,
            target,
            policies,
            inserted == 0,
            gdpr_strict,
        )?;
    }
    tx.commit()?;
    Ok(json!(true))
}

pub(super) fn finish(client: &mut Client, request: Finish) -> Result<Value> {
    let Finish {
        id,
        model,
        ok,
        usage,
        route,
        outcome,
        error_code,
        price_revision,
        estimated_cost_nanos,
        elapsed_ms,
    } = request;
    if let Some(r) = &route {
        r.check()?;
        ensure!(
            outcome.is_some()
                && (ok == error_code.is_none())
                && model.as_deref().is_none_or(|m| matches!(
                    m,
                    "mistral-large-4-0" | "mistral-medium-3-5" | "mistral-small-2603"
                ))
                && (estimated_cost_nanos.is_none() || model.is_some()),
            "Invalid receipt"
        );
    } else {
        ensure!(
            outcome.is_none()
                && error_code.is_none()
                && price_revision.is_none()
                && estimated_cost_nanos.is_none()
                && elapsed_ms.is_none(),
            "Unexpected API receipt"
        );
    }
    let r = route.as_ref();
    let rows=client.execute(
        "UPDATE pilot.model_calls
         SET finished_at=coalesce(finished_at,now()), model=$2, ok=$3,
             input_tokens=$4, cached_input_tokens=$5, cache_write_input_tokens=$6,
             output_tokens=$7, reasoning_output_tokens=$8, total_tokens=$9,
             outcome=$10,error_code=$11,price_revision=$12,estimated_cost_nanos=$13,elapsed_ms=$14
         WHERE id=$1 AND (provider,region,requested_model,effort,policy_revision)
             IS NOT DISTINCT FROM ($15,$16,$17,$18,$19)
           AND (NOT gdpr_strict OR $20)
           AND (finished_at IS NULL OR
             (model,ok,input_tokens,cached_input_tokens,cache_write_input_tokens,
              output_tokens,reasoning_output_tokens,total_tokens,outcome,error_code,price_revision,estimated_cost_nanos,elapsed_ms)
             IS NOT DISTINCT FROM ($2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14))",
        &[
            &id,&model,&ok,
            &usage.map(|u| u.input_tokens),
            &usage.and_then(|u| u.cached_input_tokens),
            &usage.and_then(|u| u.cache_write_input_tokens),
            &usage.map(|u| u.output_tokens),
            &usage.and_then(|u| u.reasoning_output_tokens),
            &usage.map(|u| u.total_tokens),
            &outcome,&error_code,&price_revision,&estimated_cost_nanos,&elapsed_ms,
            &r.map_or("codex",|r|r.provider.as_str()),&r.map(|r|&r.region),&r.map(|r|&r.model),
            &r.map(|r|&r.effort),&r.map(|r|&r.policy_revision),&r.is_some_and(|r|r.gdpr_strict)
        ])?;
    ensure!(rows == 1, "Unknown or conflicting model call");
    Ok(json!(true))
}

pub(super) fn status(
    client: &mut Client,
    mode: &str,
    revision: Option<&str>,
    blocked: BTreeMap<String, String>,
) -> Result<Value> {
    ensure!(
        revision.is_none_or(|v| (1..=64).contains(&v.len())
            && v.bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c)))
            && blocked
                .iter()
                .all(|(name, reason)| ACTIVITIES.contains(&name.as_str())
                    && matches!(
                        reason.as_str(),
                        "unauthorized"
                            | "capabilities"
                            | "unreachable"
                            | "denied"
                            | "disabled"
                            | "credentials"
                            | "provider_auth"
                            | "unavailable_model"
                            | "model_mismatch"
                            | "schema_rejected"
                            | "bad_request"
                            | "rate_limit"
                            | "capacity"
                            | "paused"
                            | "receipt_pending"
                            | "budget"
                            | "route_changed"
                    )),
        "Invalid broker status"
    );
    client.execute(
        "UPDATE pilot.live SET inference_mode=$1,inference_checked=now(),
        inference_revision=$2,inference_blocked=$3,
        problems=CASE $1 WHEN 'off' THEN problems-'inference'-'draft'-'model'-'task'
            WHEN 'codex' THEN problems-'inference' ELSE problems END",
        &[&mode, &revision, &json!(blocked)],
    )?;
    Ok(json!(true))
}
// Match the Work usage report's positive h/d durations. Parse on the
// service even when the caller uses the forwarded socket directly.
fn hours(since: &str) -> Option<i32> {
    let (n, unit) = since.split_at_checked(since.len().checked_sub(1)?)?;
    if n.len() > 5 || n.starts_with('0') || !n.bytes().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let value = n.parse::<i32>().ok()?;
    match unit {
        "h" => Some(value),
        "d" => Some(value * 24),
        _ => None,
    }
}

/// One statement gives every breakdown the same time window and snapshot.
/// A failed call with reported usage still counts towards tokens. SQL SUM
/// returns null for unmeasured groups, preserving an actual zero.
pub(in super::super) fn report(client: &mut Client, since: &str) -> Result<Value> {
    let hours = hours(since).context("--since expects a duration such as 7d or 24h")?;
    let row = client.query_one(
        "WITH window_start AS (SELECT now() - $2::integer * interval '1 hour' AS t),
         counts AS (
             SELECT activity,provider,context,model,grouping(activity,provider) AS level,
                 count(*) AS calls,coalesce(sum(items),0) AS items,
                 count(total_tokens) AS measured,
                 count(estimated_cost_nanos) AS priced,
                 count(*) FILTER (WHERE provider='mistral' AND total_tokens IS NOT NULL AND estimated_cost_nanos IS NULL) AS missing_price,
                 sum(estimated_cost_nanos) AS estimated_cost_nanos,
                 count(*) FILTER (WHERE outcome='unknown') AS unknown,
                 count(*) FILTER (WHERE outcome='rejected') AS rejected,
                 count(*) FILTER (WHERE outcome='not_dispatched') AS not_dispatched,
                 count(*) FILTER (WHERE outcome='invalid_output') AS invalid_output,
                 max(finished_at) FILTER (WHERE ok) AS last_success,
                 percentile_disc(0.95) WITHIN GROUP (ORDER BY elapsed_ms) AS p95_ms,
                 count(*) FILTER (WHERE NOT ok) AS failed,
                 count(*) FILTER (WHERE finished_at IS NOT NULL AND total_tokens IS NULL) AS missing,
                 count(*) FILTER (WHERE finished_at IS NULL) AS incomplete,
                 sum(input_tokens) AS input_tokens,
                 sum(cached_input_tokens) AS cached_input_tokens,
                 sum(cache_write_input_tokens) AS cache_write_input_tokens,
                 sum(output_tokens) AS output_tokens,
                 sum(reasoning_output_tokens) AS reasoning_output_tokens,
                 sum(total_tokens) AS total_tokens
             FROM pilot.model_calls WHERE started_at >= (SELECT t FROM window_start) AND started_at <= now()
             GROUP BY GROUPING SETS ((activity,provider,context,model), (activity), ())
         )
         SELECT jsonb_build_object(
             'routes',coalesce((SELECT jsonb_agg(to_jsonb(r)) FROM (
                SELECT activity,provider,region,requested_model,model,effort,policy_revision,price_revision,outcome,error_code,
                       gdpr_strict AS \"gdpr-strict\",
                       count(*) calls, sum(total_tokens) total_tokens, sum(estimated_cost_nanos) estimated_cost_nanos
                FROM pilot.model_calls WHERE started_at >= (SELECT t FROM window_start) AND started_at <= now()
                GROUP BY 1,2,3,4,5,6,7,8,9,10,11 ORDER BY 1,2,3,4,5,6,7,8,9,10,11) r),'[]'),
             'sessions',coalesce((SELECT jsonb_agg(to_jsonb(t)) FROM (
                SELECT s.context,s.provider,u.model,u.effort,u.activity,count(*) turns,
                       count(u.total_tokens) measured,count(*)-count(u.total_tokens) missing,
                       sum(u.input_tokens) input_tokens,sum(u.output_tokens) output_tokens,
                       sum(u.cached_tokens) cached_input_tokens,sum(u.reasoning_tokens) reasoning_output_tokens,
                       sum(u.total_tokens) total_tokens
                  FROM pilot.session_usage u JOIN pilot.sessions s ON s.id=u.session_id
                 WHERE u.recorded BETWEEN (SELECT t FROM window_start) AND now()
                 GROUP BY 1,2,3,4,5 ORDER BY 1,2,3,4,5) t),'[]'),
             'currency','USD','since',$1::text,'start',(SELECT t FROM window_start),'end',now(),
             'totals',(SELECT to_jsonb(c)-ARRAY['level','activity','provider','context','model']
                       FROM counts c WHERE level=3),
             'activities',coalesce((SELECT jsonb_agg(to_jsonb(c)-ARRAY['level','provider','context','model']
                                ORDER BY total_tokens DESC NULLS LAST,activity)
                       FROM counts c WHERE level=1),'[]'),
             'groups',coalesce((SELECT jsonb_agg(to_jsonb(c)-'level'
                                ORDER BY activity,provider,context,model)
                       FROM counts c WHERE level=0),'[]'))",
        &[&since, &hours],
    )?;
    Ok(row.get(0))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rolling_window_matches_work_report() {
        assert_eq!(hours("1h"), Some(1));
        assert_eq!(hours("7d"), Some(168));
        assert_eq!(hours("99999d"), Some(99999 * 24));
        for invalid in ["", "h", "0d", "+2d", "01d", "-1d", "1w", "2é", "100000d"] {
            assert_eq!(hours(invalid), None);
        }
    }
}
