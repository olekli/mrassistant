//! Each authenticated worker has its own persistent checkpoint store. A
//! reserved worker only advertises a public key. Setup holds the Gitea API
//! credential and must recheck the remote for each approved push.
use super::*;

#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum Setup {
    Claim {},
    Created {
        workspace: Uuid,
        attempt: Uuid,
        repository_id: i64,
        deploy_id: i64,
    },
    Failed {
        workspace: Uuid,
        attempt: Uuid,
        conflict: bool,
    },
}

#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum Writer {
    Binding {},
    Key {
        workspace: Uuid,
        public_key: String,
    },
    Verified {
        workspace: Uuid,
        repository_id: i64,
        deploy_id: i64,
    },
}

impl Sessions {
    pub(super) fn git_setup(&self, client: &mut Client, action: Setup) -> Result<Value> {
        ensure!(self.dynamic(), DENIED);
        let mut tx = client.transaction()?;
        tx.query_one(LOCK, &[])?;
        let mut result = json!({"ok":true});
        match action {
            Setup::Claim {} => {
                // Active stores continue to checkpoint during a Gitea outage.
                // A push gets a new identity check after each approval or retry.
                result=tx.query_opt("WITH candidate AS (
                    SELECT g.workspace,push.id FROM pilot.workspace_writers g JOIN pilot.workspace_intents i USING(workspace)
                    LEFT JOIN LATERAL (
                        SELECT r.id FROM pilot.session_reviews r JOIN pilot.session_git j USING(id)
                        JOIN pilot.sessions s ON s.id=r.session_id JOIN pilot.workspaces w ON w.workspace=j.workspace
                        WHERE j.workspace=g.workspace AND w.generation=s.generation AND w.route='pod'
                        AND r.expires>clock_timestamp() AND r.details->>'repository'=g.repository
                        AND (r.git_verified IS NULL OR r.git_verified<=clock_timestamp()-interval '30 seconds')
                        AND (r.state='approved' OR (r.state='claimed' AND r.claimed<clock_timestamp()-interval '90 seconds'))
                        ORDER BY r.created LIMIT 1) push ON true
                    WHERE (g.state='reserved' OR (g.state='ready' AND
                        (push.id IS NOT NULL OR g.checked_at<clock_timestamp()-interval '6 hours')))
                    AND g.public_key IS NOT NULL AND i.desired='active' AND i.phase IN ('registering','ready')
                    AND g.retry_at<=clock_timestamp() AND (g.deadline IS NULL OR g.deadline<=clock_timestamp())
                    AND NOT EXISTS(SELECT FROM pilot.workspace_installation WHERE paused)
                    ORDER BY push.id IS NULL,g.retry_at,g.workspace LIMIT 1)
                    UPDATE pilot.workspace_writers g SET attempt=gen_random_uuid(),checking=c.id,
                        deadline=clock_timestamp()+interval '2 minutes'
                    FROM candidate c WHERE g.workspace=c.workspace
                    RETURNING jsonb_build_object('workspace',g.workspace,'attempt',g.attempt,'public_key',g.public_key,
                       'repository',g.repository,'marker',g.setup_key,'repository_id',g.repository_id,'deploy_id',g.deploy_id)",
                    &[])?.map(|row|row.get(0)).unwrap_or(Value::Null);
            }
            Setup::Created {
                workspace,
                attempt,
                repository_id,
                deploy_id,
            } => {
                ensure!(repository_id > 0 && deploy_id > 0, DENIED);
                let row=tx.query_opt("UPDATE pilot.workspace_writers g SET
                        state=CASE WHEN g.state='reserved' THEN 'verifying' ELSE g.state END,
                        repository_id=$3,deploy_id=$4,attempt=NULL,deadline=NULL,retries=0,
                        checked_at=clock_timestamp(),retry_at=clock_timestamp()
                        FROM pilot.workspace_intents i
                        WHERE g.workspace=$1 AND g.attempt=$2 AND g.state IN ('reserved','ready')
                        AND (g.repository_id IS NULL OR g.repository_id=$3) AND (g.deploy_id IS NULL OR g.deploy_id=$4)
                        AND g.deadline>clock_timestamp() AND i.workspace=g.workspace AND i.desired='active'
                        AND i.phase IN ('registering','ready') AND NOT EXISTS(SELECT FROM pilot.workspace_installation WHERE paused)
                        RETURNING g.checking", &[&workspace,&attempt,&repository_id,&deploy_id])?.context(DENIED)?;
                if let Some(review) = row.get::<_, Option<Uuid>>(0) {
                    tx.execute("UPDATE pilot.session_reviews SET git_verified=clock_timestamp()
                       WHERE id=$1 AND state IN ('approved','claimed') AND expires>clock_timestamp()",&[&review])?;
                }
            }
            Setup::Failed {
                workspace,
                attempt,
                conflict,
            } => {
                ensure!(tx.execute("UPDATE pilot.workspace_writers SET attempt=NULL,deadline=NULL,
                    retries=least(12,retries+1),state=CASE WHEN $3 THEN 'blocked' ELSE state END,
                    retry_at=clock_timestamp()+(least(900,5*(1<<retries))+random()*5)*interval '1 second'
                    WHERE workspace=$1 AND attempt=$2 AND state IN ('reserved','ready') AND deadline>clock_timestamp()",
                    &[&workspace,&attempt,&conflict])?==1,DENIED);
            }
        }
        tx.commit()?;
        Ok(result)
    }

    pub(super) fn writer(
        &self,
        client: &mut Client,
        writer: &str,
        action: Writer,
    ) -> Result<Value> {
        ensure!(self.dynamic(), DENIED);
        let mut tx = client.transaction()?;
        tx.query_one(LOCK, &[])?;
        let result=match action {
            Writer::Binding{}=>tx.query_opt("SELECT jsonb_build_object('workspace',g.workspace,
                'repository',g.repository,'repository_id',g.repository_id,'deploy_id',g.deploy_id,
                'public_key',g.public_key,'state',g.state,'enabled',coalesce(w.repository=g.repository AND w.route='pod',false),
                'tip',(SELECT tip FROM pilot.session_git j WHERE j.workspace=g.workspace AND j.state='recorded'
                    ORDER BY created DESC LIMIT 1))
                FROM pilot.workspace_writers g JOIN pilot.workspace_intents i USING(workspace)
                JOIN pilot.workspaces w USING(workspace)
                WHERE g.writer=$1 AND i.desired='active' AND i.phase IN ('registering','ready')
                AND g.state IN ('reserved','verifying','ready') AND NOT EXISTS(SELECT FROM pilot.workspace_installation WHERE paused)",
                &[&writer])?.map(|row|row.get(0)).unwrap_or(Value::Null),
            Writer::Key{workspace,public_key}=>{
                ensure!(public_key.len()==80 && public_key.starts_with("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI")
                    && public_key[12..].bytes().all(|c|c.is_ascii_alphanumeric() || matches!(c,b'/'|b'+')),DENIED);
                ensure!(tx.execute("UPDATE pilot.workspace_writers g SET public_key=$3 FROM pilot.workspace_intents i
                    WHERE g.writer=$1 AND g.workspace=$2 AND g.state='reserved'
                    AND (g.public_key IS NULL OR g.public_key=$3)
                    AND i.workspace=g.workspace AND i.desired='active' AND i.phase IN ('registering','ready')
                    AND NOT EXISTS(SELECT FROM pilot.workspace_installation WHERE paused)",
                    &[&writer,&workspace,&public_key])?==1,DENIED);
                json!({"ok":true})
            }
            Writer::Verified{workspace,repository_id,deploy_id}=>{
                ensure!(tx.execute("UPDATE pilot.workspace_writers g SET state='ready' FROM pilot.workspace_intents i
                    WHERE g.writer=$1 AND g.workspace=$2 AND g.repository_id=$3 AND g.deploy_id=$4 AND g.state IN ('verifying','ready')
                    AND i.workspace=g.workspace AND i.desired='active' AND i.phase IN ('registering','ready')
                    AND NOT EXISTS(SELECT FROM pilot.workspace_installation WHERE paused)",
                    &[&writer,&workspace,&repository_id,&deploy_id])?==1,DENIED);
                registry::activate(&mut tx)?;
                json!({"ok":true})
            }
        };
        tx.commit()?;
        Ok(result)
    }
}
