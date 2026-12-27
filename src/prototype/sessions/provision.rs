//! Narrow, leased reconciliation RPCs. The caller cannot supply a namespace,
//! role, path, image, template or manifest.
use super::*;

const RESOURCES: [&str; 11] = [
    "namespace",
    "isolation",
    "account",
    "quota",
    "workspace",
    "codex-history",
    "vibe-history",
    "codex",
    "vibe",
    "observer",
    "manager",
];
pub(super) const CLAIMS: [&str; 3] = ["workspace", "codex-history", "vibe-history"];

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Evidence {
    resource: String,
    identity: Uuid,
    volume: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Attempt {
    workspace: Uuid,
    revision: i64,
    template: i32,
    attempt: Uuid,
}

#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum Provision {
    Claim {},
    Renew { claim: Attempt },
    Observed { claim: Attempt, evidence: Evidence },
    Complete { claim: Attempt },
    Failed { claim: Attempt, reason: String },
    Audit { workspace: Uuid },
}

pub(super) fn record(tx: &mut impl GenericClient, workspace: Uuid, e: &Evidence) -> Result<()> {
    ensure!(
        RESOURCES.contains(&e.resource.as_str())
            && !e.identity.is_nil()
            && e.volume
                .as_deref()
                .is_none_or(|s| CLAIMS.contains(&e.resource.as_str())
                    && !s.is_empty()
                    && s.len() <= 253
                    && s.bytes().all(|c| c.is_ascii_lowercase()
                        || c.is_ascii_digit()
                        || matches!(c, b'-' | b'.'))),
        DENIED
    );
    // Once observed, no object may disappear or change UID. A pending
    // WaitForFirstConsumer claim may acquire its first volume name once.
    ensure!(tx.execute("INSERT INTO pilot.workspace_resources(workspace,resource,identity,volume)
        VALUES($1,$2,$3,$4) ON CONFLICT(workspace,resource) DO UPDATE SET volume=excluded.volume
        WHERE pilot.workspace_resources.identity=excluded.identity AND
         (pilot.workspace_resources.volume IS NULL OR pilot.workspace_resources.volume=excluded.volume)",
        &[&workspace,&e.resource,&e.identity,&e.volume])?==1,"Unexpected workspace resource");
    Ok(())
}

pub(super) fn complete_inventory(
    tx: &mut impl GenericClient,
    workspace: Uuid,
    adopt: bool,
) -> Result<()> {
    let found: Vec<String> = tx
        .query(
            "SELECT resource FROM pilot.workspace_resources WHERE workspace=$1",
            &[&workspace],
        )?
        .iter()
        .map(|r| r.get(0))
        .collect();
    ensure!(
        RESOURCES
            .iter()
            .all(|&key| (adopt && matches!(key, "observer" | "manager"))
                || found.iter().any(|k| k == key)),
        "Incomplete workspace inventory"
    );
    Ok(())
}

fn proof(tx: &mut impl GenericClient, a: &Attempt) -> Result<()> {
    ensure!(
        tx.query_opt(
            "SELECT FROM pilot.workspace_intents i JOIN pilot.workspaces w USING(workspace)
          JOIN pilot.contexts c ON c.name=w.context CROSS JOIN pilot.workspace_installation p
          WHERE i.workspace=$1 AND i.attempt=$2 AND i.revision=$3 AND i.template=$4
          AND i.deadline>clock_timestamp() AND i.desired='active' AND NOT c.archived
          AND NOT p.paused AND c.gdpr_strict=w.strict FOR UPDATE OF i",
            &[&a.workspace, &a.attempt, &a.revision, &a.template]
        )?
        .is_some(),
        DENIED
    );
    Ok(())
}

impl Sessions {
    pub(super) fn provision(&self, client: &mut Client, action: Provision) -> Result<Value> {
        ensure!(self.dynamic(), DENIED);
        let mut tx = client.transaction()?;
        tx.query_one(LOCK, &[])?;
        let mut result = json!({"ok":true});
        match action {
            Provision::Claim {} => {
                result=tx.query_opt("WITH candidate AS (
                    SELECT i.workspace FROM pilot.workspace_intents i JOIN pilot.workspaces w USING(workspace)
                    JOIN pilot.contexts c ON c.name=w.context CROSS JOIN pilot.workspace_installation p
                    WHERE i.desired='active' AND NOT c.archived AND c.gdpr_strict=w.strict
                    AND NOT p.paused AND i.phase<>'blocked' AND i.retry_at<=clock_timestamp()
                    AND (i.deadline IS NULL OR i.deadline<=clock_timestamp())
                    ORDER BY i.retry_at,i.workspace LIMIT 1 FOR UPDATE OF i SKIP LOCKED)
                    UPDATE pilot.workspace_intents i SET attempt=gen_random_uuid(),deadline=clock_timestamp()+interval '60 seconds'
                    FROM candidate WHERE i.workspace=candidate.workspace
                    RETURNING jsonb_build_object('claim',jsonb_build_object('workspace',i.workspace,
                    'attempt',i.attempt,'revision',i.revision,'template',i.template),'expires',i.deadline,
                    'observed',coalesce((SELECT jsonb_object_agg(resource,jsonb_build_object(
                    'identity',identity,'volume',volume)) FROM pilot.workspace_resources r WHERE r.workspace=i.workspace),'{}'))",&[])?
                    .map(|r|r.get(0)).unwrap_or(Value::Null);
            }
            Provision::Renew { claim } => {
                proof(&mut tx, &claim)?;
                result=tx.query_one("UPDATE pilot.workspace_intents SET deadline=clock_timestamp()+interval '60 seconds'
                    WHERE workspace=$1 RETURNING jsonb_build_object('expires',deadline)",&[&claim.workspace])?.get(0);
            }
            Provision::Observed { claim, evidence } => {
                proof(&mut tx, &claim)?;
                record(&mut tx, claim.workspace, &evidence)?;
            }
            Provision::Complete { claim } => {
                proof(&mut tx, &claim)?;
                complete_inventory(&mut tx, claim.workspace, false)?;
                tx.execute("UPDATE pilot.workspace_intents SET completed=revision,attempt=NULL,deadline=NULL,
                    problem=NULL,retries=0,retry_at=clock_timestamp()+interval '5 minutes',
                    phase=CASE WHEN phase='ready' THEN phase ELSE 'registering' END,last_checked=clock_timestamp()
                    WHERE workspace=$1",&[&claim.workspace])?;
                registry::activate(&mut tx)?;
            }
            Provision::Failed { claim, reason } => {
                proof(&mut tx, &claim)?;
                let blocked = matches!(reason.as_str(), "quarantine" | "conflict" | "storage_lost");
                ensure!(
                    blocked
                        || matches!(
                            reason.as_str(),
                            "denied"
                                | "unavailable"
                                | "storage_limit"
                                | "invalid"
                                | "busy"
                                | "version_unsupported"
                        ),
                    DENIED
                );
                tx.execute("UPDATE pilot.workspace_intents SET problem=$2,attempt=NULL,deadline=NULL,
                    phase=CASE WHEN $3 THEN 'blocked' WHEN phase='ready' THEN phase ELSE 'failed' END,
                    retries=least(12,retries+1),retry_at=clock_timestamp()+
                       (least(900,5*(1<<retries))+random()*5)*interval '1 second'
                    WHERE workspace=$1",&[&claim.workspace,&reason,&blocked])?;
                if blocked {
                    tx.execute(
                        "UPDATE pilot.workspaces SET route='disabled' WHERE workspace=$1",
                        &[&claim.workspace],
                    )?;
                    tx.execute("UPDATE pilot.sessions s SET state='draining',handle=NULL,reason='quarantine'
                        FROM pilot.workspaces w WHERE w.context=s.context AND w.workspace=$1 AND s.state IN ('starting','running')",
                        &[&claim.workspace])?;
                }
            }
            Provision::Audit { workspace } => {
                ensure!(tx.execute("UPDATE pilot.workspace_intents SET retry_at=clock_timestamp()
                    WHERE workspace=$1 AND desired='active' AND phase<>'blocked' AND attempt IS NULL",&[&workspace])?==1,DENIED);
            }
        }
        tx.commit()?;
        Ok(result)
    }

    pub(super) fn retry(&self, client: &mut Client, context: &str) -> Result<Value> {
        ensure!(self.dynamic(), DENIED);
        ensure!(client.execute("UPDATE pilot.workspace_intents i SET retry_at=clock_timestamp(),phase='preparing',
                problem=NULL FROM pilot.workspaces w WHERE w.workspace=i.workspace AND w.context=$1 AND
                i.desired='active' AND i.phase='failed' AND (deadline IS NULL OR deadline<=clock_timestamp())",
                &[&context])?==1,"Only a failed setup can be retried");
        Ok(json!({"state":"preparing"}))
    }
}

pub(super) fn bound_volume(
    tx: &mut impl GenericClient,
    workspace: Uuid,
    revision: i64,
    evidence: &Evidence,
) -> Result<()> {
    ensure!(CLAIMS.contains(&evidence.resource.as_str()) && evidence.volume.is_some() &&
        tx.query_opt("SELECT FROM pilot.workspace_intents i JOIN pilot.workspace_resources r USING(workspace)
            WHERE i.workspace=$1 AND i.revision=$2 AND i.completed=$2 AND r.resource=$3 AND r.identity=$4 AND i.desired='active'",
            &[&workspace,&revision,&evidence.resource,&evidence.identity])?.is_some(),DENIED);
    record(tx, workspace, evidence)
}
