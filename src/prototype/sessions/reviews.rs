//! The reader approves immutable snapshots. Neither a shell nor the MCP
//! transport gets the reader socket or can choose a publication destination.
use super::*;
use crate::sandbox_wire::{Blob, filename};
use base64::{Engine, engine::general_purpose::STANDARD};
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;

const STALE: &str = "Review expired or changed. Refresh the list.";
const BUSY: &str = "Finish pending reviews or checkpoints first";

fn freeze(root: &Path, id: Uuid, raw: &[u8]) -> Result<()> {
    let mut file = fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(root.join(id.to_string()))?;
    file.write_all(raw)?;
    file.sync_all()?;
    fs::File::open(root)?.sync_all()?;
    Ok(())
}

fn frozen(root: &Path, id: Uuid, digest: &str) -> Result<Vec<u8>> {
    let path = root.join(id.to_string());
    let meta = path.symlink_metadata()?;
    ensure!(
        meta.is_file() && meta.len() <= crate::sandbox_wire::FILE as u64,
        STALE
    );
    let bytes = fs::read(path)?;
    ensure!(hash(&bytes) == digest, STALE);
    Ok(bytes)
}

pub(super) fn insert(
    client: &mut Client,
    claim: Claim,
    id: Uuid,
    kind: &str,
    digest: &str,
    details: &Value,
) -> Result<Value> {
    let mut tx = client.transaction()?;
    tx.query_one(LOCK, &[])?;
    lifecycle::current(&mut tx, claim)?;
    ensure!(
        tx.query_one(
            "SELECT count(*) FROM pilot.session_reviews
        WHERE state IN ('pending','claimed','approved') AND session_id=$1",
            &[&claim.lease]
        )?
        .get::<_, i64>(0)
            < 16,
        BUSY
    );
    tx.execute(
        "INSERT INTO pilot.session_reviews(id,session_id,kind,sha256,details,state)
        VALUES($1,$2,$3,$4,$5,'pending')",
        &[&id, &claim.lease, &kind, &digest, &details],
    )?;
    tx.commit()?;
    Ok(
        json!({"id":id,"kind":kind,"state":"pending","sha256":digest,"review":"Open the trusted Session controls in the reader to review."}),
    )
}

pub(super) fn list(client: &mut Client, context: &str, id: Option<Uuid>) -> Result<Value> {
    let items=client.query("SELECT jsonb_build_object('id',r.id,'kind',r.kind,'sha256',r.sha256,
           'state',r.state,'created',r.created,'expires',r.expires,'result',r.result,
           'provider',s.provider,'details',CASE WHEN $2::uuid IS NULL THEN r.details-'diff'-'preview' ELSE r.details END)
         FROM pilot.session_reviews r JOIN pilot.sessions s ON s.id=r.session_id
         WHERE s.context=$1 AND ($2 IS NULL OR r.id=$2)
         ORDER BY (r.state='pending') DESC,r.created DESC LIMIT 48",
         &[&context,&id])?.into_iter().map(|r|r.get::<_,Value>(0)).collect::<Vec<_>>();
    if id.is_some() {
        return items.into_iter().next().context(STALE);
    }
    Ok(json!({"items":items}))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Export {
    filename: String,
    blob: Blob,
}

impl Sessions {
    pub(super) fn export(
        &self,
        client: &mut Client,
        scope: &Scope,
        id: Uuid,
        args: Value,
    ) -> Result<Value> {
        let Export {
            filename: name,
            blob,
        } = serde_json::from_value(args)?;
        ensure!(
            filename(&name),
            "Use a simple basename up to 160 UTF-8 bytes ending in .txt, .csv, .json or .pdf"
        );
        let bytes = blob
            .verify()
            .context("Use an unchanged export file up to 10 MiB")?;
        let preview = if name.ends_with(".pdf") {
            ensure!(bytes.starts_with(b"%PDF-"), "Invalid PDF header");
            json!("Binary PDF. Review the original in the workspace before approving.")
        } else {
            let text = std::str::from_utf8(&bytes).context("Export text must use UTF-8")?;
            ensure!(!text.contains('\0'), "Binary export");
            json!(text.chars().take(16384).collect::<String>())
        };
        let details = json!({"filename":name,"size":blob.size,"preview":preview,
                "partial":name.ends_with(".pdf") || preview.as_str().is_some_and(|p|p.len()<bytes.len())});
        let root = &self.current()?.root;
        freeze(root, id, &bytes)?;
        let result = insert(client, scope.claim, id, "export", &blob.sha256, &details);
        if result.is_err() {
            let _ = fs::remove_file(root.join(id.to_string()));
        }
        result
    }

    pub(super) fn review(
        &self,
        client: &mut Client,
        _live: &live::Live,
        context: &str,
        id: Uuid,
        digest: &str,
        approve: bool,
    ) -> Result<Value> {
        let mut tx = client.transaction()?;
        tx.query_one(LOCK, &[])?;
        let policy = self.mapping(&mut tx, context)?;
        let row=tx.query_opt("SELECT r.kind,r.details,s.id,s.pod,s.generation,r.state
           FROM pilot.session_reviews r JOIN pilot.sessions s ON r.session_id=s.id
           WHERE r.id=$1 AND s.context=$2 AND r.sha256=$3 AND r.expires>clock_timestamp() FOR UPDATE OF s,r",
           &[&id,&context,&digest])?.context(STALE)?;
        let state: &str = row.get(5);
        if (approve && matches!(state, "approved" | "claimed" | "complete"))
            || (!approve && state == "rejected")
        {
            return Ok(json!({"state":state}));
        }
        ensure!(state == "pending", STALE);
        let kind: &str = row.get(0);
        let details: Value = row.get(1);
        let claim = Claim {
            lease: row.get(2),
            pod: row.get(3),
            generation: row.get(4),
        };
        if approve {
            lifecycle::current(&mut tx, claim)?;
            ensure!(
                claim.generation == policy.generation && !policy.read_only,
                STALE
            );
            if kind == "export" {
                frozen(&self.current()?.root, id, digest)?;
            } else {
                ensure!(hash(&serde_json::to_vec(&details)?) == digest, STALE);
            }
            if kind == "git" {
                ensure!(tx.query_opt("SELECT 1 FROM pilot.session_git g WHERE g.id=$1 AND g.tip=$2 AND g.state='recorded'
                    AND NOT EXISTS(SELECT FROM pilot.session_git n WHERE n.workspace=g.workspace AND n.created>g.created
                    AND n.state IN ('queued','claiming','recorded'))",&[&id,&details["tip"].as_str()])?.is_some(),STALE);
            }
        }
        let status = if !approve {
            "rejected"
        } else if matches!(kind, "git" | "export") {
            "approved"
        } else {
            "claimed"
        };
        tx.execute("UPDATE pilot.session_reviews SET state=$2,claimed=CASE WHEN $2='claimed' THEN clock_timestamp() END WHERE id=$1",
            &[&id,&status])?;
        tx.commit()?;
        if status != "claimed" {
            return Ok(json!({"state":status}));
        }
        // No blind replay after connection loss. The reader can reconcile an
        // uncertain change against the domain's revision or operation ID.
        let result = catalog::apply(client, context, id, kind, details, Guard::approved(claim));
        let state = match &result {
            Ok(_) => "complete",
            Err(e) if e.is::<postgres::Error>() || e.is::<std::io::Error>() => "uncertain",
            Err(_) => "failed",
        };
        client.execute(
            "UPDATE pilot.session_reviews SET state=$2,result=$3 WHERE id=$1",
            &[&id, &state, &json!({"state":state})],
        )?;
        result.map(|_| json!({"state":state}))
    }

    pub(in super::super) fn claim_export(&self, client: &mut Client) -> Result<Value> {
        let installed = self.current()?;
        let mut tx = client.transaction()?;
        let Some(row)=tx.query_opt("SELECT r.id,s.context,r.sha256,r.details,s.generation FROM pilot.session_reviews r
            JOIN pilot.sessions s ON r.session_id=s.id JOIN pilot.workspaces w USING(context)
            JOIN pilot.contexts c ON c.name=w.context
            WHERE r.kind='export' AND (r.state='approved' OR (r.state='claimed' AND r.claimed<clock_timestamp()-interval '15 seconds'))
              AND r.expires>clock_timestamp() AND w.route='pod' AND w.generation=s.generation AND NOT c.archived
              AND c.gdpr_strict=w.strict ORDER BY r.created LIMIT 1 FOR UPDATE OF r SKIP LOCKED",&[])?
        else{return Ok(Value::Null);};
        let id: Uuid = row.get(0);
        let context: &str = row.get(1);
        let digest: &str = row.get(2);
        let details: Value = row.get(3);
        let binding = self.mapping(&mut tx, context)?;
        ensure!(
            binding.generation == row.get::<_, Uuid>(4) && !binding.read_only,
            STALE
        );
        let Ok(raw) = frozen(&installed.root, id, digest) else {
            tx.execute(
                "UPDATE pilot.session_reviews SET state='failed' WHERE id=$1",
                &[&id],
            )?;
            tx.commit()?;
            return Ok(Value::Null);
        };
        let receipt = self.dynamic().then(Uuid::new_v4);
        tx.execute("UPDATE pilot.session_reviews SET state='claimed',claimed=clock_timestamp(),receipt=$2,git_verified=NULL WHERE id=$1",&[&id,&receipt])?;
        tx.commit()?;
        let mut job = json!({"id":id,"context":context,"filename":details["filename"],"sha256":digest,"size":raw.len(),"data":STANDARD.encode(raw)});
        if let Some(value) = receipt {
            job["receipt"] = json!(value);
            job["workspace"] = json!(binding.workspace);
        }
        Ok(job)
    }

    pub(in super::super) fn ack_export(
        &self,
        client: &mut Client,
        id: Uuid,
        sha256: &str,
        copy: Option<u16>,
        receipt: Option<Uuid>,
    ) -> Result<Value> {
        ensure!(copy.is_none_or(|n| (1..=9999).contains(&n)), DENIED);
        let state = if copy.is_some() { "complete" } else { "failed" };
        let row=client.query_opt("UPDATE pilot.session_reviews SET state=$3,result=$4
           WHERE id=$1 AND sha256=$2 AND kind='export' AND receipt IS NOT DISTINCT FROM $5
           AND EXISTS(SELECT FROM pilot.sessions s JOIN pilot.workspaces w USING(context)
             WHERE s.id=pilot.session_reviews.session_id AND s.generation=w.generation AND w.route='pod')
           AND (state='claimed' OR (state=$3 AND result=$4)) RETURNING state",
           &[&id,&sha256,&state,&json!({"copy":copy,"published":copy.is_some()}),&receipt])?.context(DENIED)?;
        let checked: &str = row.get(0);
        Ok(json!({"status":if checked=="complete"{"published"}else{"failed"}}))
    }
}

#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum Git {
    Poll {
        workspace: Uuid,
    },
    Record {
        workspace: Uuid,
        id: Uuid,
        tip: String,
        remote_tip: Option<String>,
        diff: String,
    },
    Pushed {
        workspace: Uuid,
        id: Uuid,
        tip: String,
    },
    Failed {
        workspace: Uuid,
        id: Uuid,
        conflict: bool,
    },
}

fn oid(value: &str) -> bool {
    value.len() == 40
        && value
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}

pub(super) fn git_status(
    client: &mut Client,
    scope: &Scope,
    action: &str,
    args: Value,
    push_policy: &str,
) -> Result<Value> {
    ensure!(
        scope.repository.is_some() && args == json!({}),
        "Git unavailable or unexpected arguments"
    );
    let row=client.query_one("SELECT jsonb_build_object('repository',w.repository,
        'base',(SELECT tip FROM pilot.session_git g WHERE g.workspace=w.workspace AND g.state='recorded' ORDER BY created DESC LIMIT 1),
        'checkpoint',(SELECT jsonb_build_object('id',g.id,'state',g.state,'tip',g.tip,'summary',g.summary,'push',r.state,
                    'diff',CASE WHEN $2 THEN g.changes END) FROM pilot.session_git g LEFT JOIN pilot.session_reviews r USING(id)
                    WHERE g.workspace=w.workspace ORDER BY g.created DESC LIMIT 1),
        'remote',(SELECT g.tip FROM pilot.session_git g JOIN pilot.session_reviews r USING(id)
                    WHERE g.workspace=w.workspace AND r.state='complete' ORDER BY g.created DESC LIMIT 1))
        FROM pilot.workspaces w WHERE w.workspace=$1",&[&scope.workspace,&(action=="git_diff")])?;
    let mut status: Value = row.get(0);
    status["push_policy"] = json!(push_policy);
    Ok(status)
}

impl Sessions {
    pub(super) fn checkpoint(
        &self,
        client: &mut Client,
        scope: &Scope,
        id: Uuid,
        mut args: Value,
    ) -> Result<Value> {
        #[derive(Deserialize)]
        #[serde(deny_unknown_fields)]
        struct Snapshot {
            base: Option<String>,
            summary: String,
            files: Vec<Value>,
            deleted: Vec<String>,
        }
        // Validate the untrusted tool arguments before stamping the policy.
        // The worker and the receipt handler see the same immutable manifest.
        let spec = Snapshot::deserialize(&args)?;
        let installed = self.current()?;
        let push_policy = installed.config.git_push_policy();
        if push_policy == "automatic" {
            args["auto_push"] = json!(true);
        }
        let raw = serde_json::to_vec(&args)?;
        ensure!(
            scope.repository.is_some() && spec.base.as_deref().is_none_or(oid),
            "Git disabled or invalid checkpoint"
        );
        ensure!(
            raw.len() <= 6 * 1024 * 1024,
            "Encoded checkpoint exceeds 6 MiB. Reduce the file set."
        );
        let count = spec.files.len() + spec.deleted.len();
        ensure!(
            (1..=256).contains(&count),
            "Expected 1–256 checkpoint files and deletions combined, received {count}"
        );
        ensure!(
            (1..=160).contains(&spec.summary.len()) && !spec.summary.chars().any(char::is_control),
            "Use a printable summary of 1–160 UTF-8 bytes"
        );
        let mut tx = client.transaction()?;
        tx.query_one(LOCK, &[])?;
        lifecycle::current(&mut tx, scope.claim)?;
        let row=tx.query_one("SELECT (SELECT tip FROM pilot.session_git WHERE workspace=$1 AND state='recorded' ORDER BY created DESC LIMIT 1),
           EXISTS(SELECT FROM pilot.session_git g LEFT JOIN pilot.session_reviews r USING(id)
              WHERE g.workspace=$1 AND (g.state IN ('queued','claiming') OR r.state IN ('approved','claimed')))",&[&scope.workspace])?;
        ensure!(
            row.get::<_, Option<String>>(0) == spec.base,
            "Stale checkpoint. Check git_status."
        );
        ensure!(!row.get::<_, bool>(1), BUSY);
        tx.execute(
            "INSERT INTO pilot.session_git(id,session_id,workspace,manifest,base,summary,state)
            VALUES($1,$2,$3,$4,$5,$6,'queued')",
            &[
                &id,
                &scope.claim.lease,
                &scope.workspace,
                &hash(&raw),
                &spec.base,
                &spec.summary,
            ],
        )?;
        freeze(&installed.root, id, &raw)?;
        tx.commit()?;
        let push = if push_policy == "automatic" {
            "automatic for changes after repository verification"
        } else {
            "requires a separate review of the diff"
        };
        Ok(json!({"id":id,"state":"queued","push_policy":push_policy,"push":push}))
    }

    pub(super) fn git(
        &self,
        client: &mut Client,
        writer: Option<&str>,
        receipt: Option<Uuid>,
        generation: Option<Uuid>,
        action: Git,
    ) -> Result<Value> {
        let workspace = match &action {
            Git::Poll { workspace }
            | Git::Record { workspace, .. }
            | Git::Failed { workspace, .. }
            | Git::Pushed { workspace, .. } => *workspace,
        };
        let installed = self.current()?;
        let mut tx = client.transaction()?;
        tx.query_one(LOCK, &[])?;
        let row = tx
            .query_opt(
                "SELECT w.context FROM pilot.workspaces w JOIN pilot.contexts c ON c.name=w.context
            WHERE w.workspace=$1 AND w.strict=c.gdpr_strict AND NOT c.archived AND w.route='pod'
            AND w.repository IS NOT NULL AND ($2::text IS NULL OR EXISTS(
                SELECT FROM pilot.workspace_writers g WHERE g.writer=$2 AND g.workspace=w.workspace
                    AND g.repository=w.repository AND g.state='ready')) FOR SHARE OF w,c",
                &[&workspace, &writer],
            )?
            .context(DENIED)?;
        let policy = self.mapping(&mut tx, row.get(0))?;
        ensure!(
            self.dynamic() == writer.is_some() && !policy.read_only,
            DENIED
        );
        let job_receipt = self.dynamic().then(Uuid::new_v4);
        let give = |mut job: Value| {
            if let Some(key) = job_receipt {
                job["receipt"] = json!(key);
                job["generation"] = json!(policy.generation);
            }
            job
        };
        if self.dynamic() {
            if let Git::Record { id, .. } | Git::Failed { id, .. } | Git::Pushed { id, .. } =
                &action
            {
                ensure!(generation==Some(policy.generation) && receipt.is_some() &&
                    tx.query_opt("SELECT FROM pilot.session_git g JOIN pilot.sessions s ON s.id=g.session_id
                      LEFT JOIN pilot.session_reviews r ON r.id=g.id
                      WHERE g.workspace=$1 AND g.id=$2 AND s.generation=$3 AND
                      ((g.state='claiming' AND g.receipt=$4) OR
                       (r.state IN ('claimed','complete') AND r.receipt=$4 AND r.expires>clock_timestamp()))",
                      &[&workspace,id,&generation,&receipt])?.is_some(),STALE);
            } else {
                ensure!(generation.is_none() && receipt.is_none(), DENIED);
            }
        }
        match action {
            Git::Poll { .. } => {
                if let Some(row)=tx.query_opt("SELECT g.id,g.tip,g.remote_tip FROM pilot.session_git g
                    JOIN pilot.session_reviews r USING(id) JOIN pilot.sessions s ON s.id=g.session_id
                    WHERE g.workspace=$1 AND s.generation=$2 AND r.expires>clock_timestamp()
                    AND ($3::boolean=false OR (r.git_verified>clock_timestamp()-interval '30 seconds'
                            AND r.details->>'repository'=$4)) AND
                    (r.state='approved' OR (r.state='claimed' AND r.claimed<clock_timestamp()-interval '90 seconds'))
                    ORDER BY r.created LIMIT 1 FOR UPDATE OF r",&[&workspace,&policy.generation,&self.dynamic(),&policy.repository])?{
                    let id:Uuid=row.get(0);
                    tx.execute("UPDATE pilot.session_reviews SET state='claimed',claimed=clock_timestamp(),receipt=$2,git_verified=NULL WHERE id=$1",&[&id,&job_receipt])?;
                    tx.commit()?;
                    return Ok(give(json!({"op":"push","id":id,"repository":policy.repository,"tip":row.get::<_,String>(1),"remote_tip":row.get::<_,Option<String>>(2)})));
                }
                let Some(row)=tx.query_opt("SELECT g.id,g.manifest,g.base,
                   (SELECT p.tip FROM pilot.session_git p JOIN pilot.session_reviews r USING(id)
                        WHERE p.workspace=g.workspace AND r.state='complete' ORDER BY p.created DESC LIMIT 1)
                   FROM pilot.session_git g JOIN pilot.sessions s ON g.session_id=s.id
                   WHERE g.workspace=$1 AND s.generation=$2 AND (g.state='queued' OR
                    (g.state='claiming' AND g.claimed<clock_timestamp()-interval '90 seconds'))
                   ORDER BY g.created LIMIT 1 FOR UPDATE OF g",&[&workspace,&policy.generation])?
                else{return Ok(json!({"op":"idle"}));};
                let id: Uuid = row.get(0);
                let Ok(raw) = frozen(&installed.root, id, row.get(1)) else {
                    tx.execute(
                        "UPDATE pilot.session_git SET state='failed' WHERE id=$1",
                        &[&id],
                    )?;
                    tx.commit()?;
                    return Ok(json!({"op":"idle"}));
                };
                tx.execute("UPDATE pilot.session_git SET state='claiming',claimed=clock_timestamp(),receipt=$2 WHERE id=$1",&[&id,&job_receipt])?;
                tx.commit()?;
                return Ok(give(
                    json!({"op":"checkpoint","id":id,"repository":policy.repository,"snapshot":serde_json::from_slice::<Value>(&raw)?,
                    "remote_tip":row.get::<_,Option<String>>(3)}),
                ));
            }
            Git::Record {
                id,
                tip,
                remote_tip,
                diff,
                ..
            } => {
                ensure!(
                    oid(&tip) && remote_tip.as_deref().is_none_or(oid) && diff.len() <= 262144,
                    DENIED
                );
                let row=tx.query_opt("UPDATE pilot.session_git SET state='recorded',tip=$3,remote_tip=$4,changes=$5
                    WHERE id=$1 AND workspace=$2 AND state='claiming' RETURNING session_id,summary,manifest,base",
                    &[&id,&workspace,&tip,&remote_tip,&diff])?.context(STALE)?;
                let lease: Uuid = row.get(0);
                // Require the policy at submission and at recording. A previously
                // queued manual checkpoint never becomes an automatic push.
                #[derive(Deserialize)]
                struct Authorization {
                    #[serde(default)]
                    auto_push: bool,
                }
                let automatic = if installed.config.git_push_policy() == "automatic" {
                    let raw = frozen(&installed.root, id, row.get(2))?;
                    serde_json::from_slice::<Authorization>(&raw)?.auto_push
                } else {
                    false
                };
                let mut details = json!({"repository":policy.repository,"summary":row.get::<_,String>(1),"manifest":row.get::<_,String>(2),
                    "tip":tip,"base":row.get::<_,Option<String>>(3),"remote_tip":remote_tip,"diff":diff});
                if automatic {
                    details["authorization"] = json!("automatic");
                }
                let digest = hash(&serde_json::to_vec(&details)?);
                tx.execute(
                    "UPDATE pilot.session_reviews r SET state='expired' FROM pilot.session_git g
                    WHERE g.id=r.id AND g.workspace=$1 AND r.state='pending'",
                    &[&workspace],
                )?;
                if !diff.is_empty() {
                    // Closing a session can race its final checkpoint. Only
                    // interactive approvals require an open session. Both use
                    // the same verified writer, tip checks and completion receipt.
                    tx.execute(
                        "INSERT INTO pilot.session_reviews(id,session_id,kind,sha256,details,state)
                         SELECT $1,id,'git',$3,$4,CASE WHEN $5 THEN 'approved' ELSE 'pending' END
                         FROM pilot.sessions WHERE id=$2 AND (state='running' OR $5)",
                        &[&id, &lease, &digest, &details, &automatic],
                    )?;
                }
            }
            Git::Pushed { id, tip, .. } => {
                ensure!(tx.execute("UPDATE pilot.session_reviews r SET state='complete',result=jsonb_build_object('tip',g.tip)
                    FROM pilot.session_git g WHERE g.id=$1 AND r.id=g.id AND g.workspace=$2 AND g.tip=$3
                    AND r.state IN ('claimed','complete')",&[&id,&workspace,&tip])?==1,STALE);
            }
            Git::Failed { id, conflict, .. } => {
                let state = if conflict { "conflict" } else { "failed" };
                if tx.execute("UPDATE pilot.session_git SET state=$3 WHERE id=$1 AND workspace=$2 AND state='claiming'",
                     &[&id,&workspace,&state])?==0{
                    ensure!(tx.execute("UPDATE pilot.session_reviews r SET state=$3 FROM pilot.session_git g
                        WHERE r.id=$1 AND g.id=r.id AND g.workspace=$2 AND r.state='claimed'",
                        &[&id,&workspace,&state])?==1,STALE);
                }
            }
        }
        tx.commit()?;
        Ok(json!({"ok":true}))
    }

    // Only private server-owned UUID files live here. Also recover files
    // left by a crash between fsync and transaction commit.
    pub(super) fn cleanup(&self, client: &mut Client) -> Result<()> {
        let Some(installed) = &self.0 else {
            return Ok(());
        };
        let mut last = installed
            .last_clean
            .lock()
            .map_err(|_| anyhow::anyhow!(DENIED))?;
        if last.is_some_and(|t| t.elapsed().as_secs() < 30) {
            return Ok(());
        }
        *last = Some(std::time::Instant::now());
        drop(last);
        client.execute("UPDATE pilot.session_reviews SET state=CASE WHEN state='claimed' THEN 'uncertain' ELSE 'expired' END
           WHERE (state IN ('approved','claimed') AND expires<=clock_timestamp())
            OR (kind NOT IN ('export','git') AND state='claimed' AND claimed<clock_timestamp()-interval '5 minutes')",&[])?;
        client.execute(
            "DELETE FROM pilot.session_receipts WHERE created<clock_timestamp()-interval '7 days'",
            &[],
        )?;
        client.execute("UPDATE pilot.session_reviews SET details=details-'diff'-'preview' WHERE
            created<clock_timestamp()-interval '1 day' AND (details ? 'diff' OR details ? 'preview')",&[])?;
        client.execute("UPDATE pilot.session_git SET changes=NULL WHERE changes IS NOT NULL AND created<clock_timestamp()-interval '1 day'",&[])?;
        let keep:HashSet<Uuid>=client.query("SELECT id FROM pilot.session_reviews WHERE kind='export' AND state IN ('pending','approved','claimed')
            UNION SELECT id FROM pilot.session_git WHERE state IN ('queued','claiming')",&[])?.into_iter().map(|r|r.get(0)).collect();
        for entry in fs::read_dir(&installed.root)?.flatten() {
            if let Some(id) = entry
                .file_name()
                .to_str()
                .and_then(|s| Uuid::parse_str(s).ok())
                && !keep.contains(&id)
                && entry
                    .metadata()?
                    .modified()?
                    .elapsed()
                    .is_ok_and(|age| age.as_secs() > 60)
            {
                let _ = fs::remove_file(entry.path());
            }
        }
        Ok(())
    }
}
