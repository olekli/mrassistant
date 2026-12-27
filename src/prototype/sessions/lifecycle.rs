use super::*;

#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum Manager {
    Sync {
        #[serde(default)]
        pressure: bool,
    },
    Bind {
        lease: Uuid,
        pod: Uuid,
        epoch: Uuid,
    },
    Heartbeat {
        claim: Claim,
        ready: bool,
        epoch: Option<Uuid>,
        observation: Option<activity::Observation>,
    },
    Reclaim {
        claim: Claim,
        key: Uuid,
        observation: activity::Observation,
        #[serde(default)]
        pressure: bool,
    },
    Volume {
        workspace: Uuid,
        revision: i64,
        evidence: provision::Evidence,
    },
    Register {
        workspace: Uuid,
        revision: i64,
        namespace: Uuid,
    },
    Provider {
        provider: String,
        status: String,
    },
    Drain {
        lease: Uuid,
        reason: String,
    },
    Closed {
        lease: Uuid,
        pod: Option<Uuid>,
    },
    Ticket {
        ticket: Uuid,
    },
    Verify {
        claim: Claim,
        handle: Uuid,
    },
    Detach {
        lease: Uuid,
        handle: Uuid,
    },
}

const CURRENT: &str = "SELECT s.context,s.provider,w.workspace,
       w.policy || jsonb_build_object('workspace',w.workspace,'generation',w.generation,'route',w.route,
         'providers',w.providers,'repository',w.repository),w.repository
    FROM pilot.sessions s JOIN pilot.workspaces w USING(context)
    JOIN pilot.contexts c ON c.name=s.context CROSS JOIN pilot.live l
    WHERE s.id=$1 AND s.pod=$2 AND s.generation=$3 AND w.generation=s.generation
      AND s.expires>clock_timestamp() AND w.route='pod' AND NOT c.archived
      AND s.provider=ANY(w.providers) AND w.strict=c.gdpr_strict
      AND (NOT c.gdpr_strict OR s.provider='vibe')
      AND (s.state='running' OR ($4 AND s.state='starting'))
      AND s.heartbeat>clock_timestamp()-interval '30 seconds'
      AND (l.context_settings->'order') ? s.context
      AND (s.provider='vibe' OR NOT EXISTS(
        SELECT FROM pilot.messages m JOIN pilot.contexts strict ON strict.gdpr_strict AND strict.name=ANY(m.contexts)
        WHERE s.context=ANY(m.contexts)))";

pub(in super::super) fn current(tx: &mut impl GenericClient, claim: Claim) -> Result<()> {
    ensure!(
        tx.query_opt(
            &format!("{CURRENT} FOR SHARE OF s,w,c"),
            &[&claim.lease, &claim.pod, &claim.generation, &false]
        )?
        .is_some(),
        DENIED
    );
    Ok(())
}

pub(super) fn stop(client: &mut Client, context: &str, lease: Uuid) -> Result<Value> {
    let changed = client.execute(
        "UPDATE pilot.sessions SET state='draining',reason='requested',handle=NULL
        WHERE id=$1 AND context=$2 AND state IN ('starting','running')",
        &[&lease, &context],
    )?;
    if changed == 0 {
        ensure!(
            client
                .query_opt(
                    "SELECT 1 FROM pilot.sessions WHERE id=$1 AND context=$2",
                    &[&lease, &context]
                )?
                .is_some(),
            DENIED
        );
    }
    Ok(json!({"state":"draining"}))
}

fn snapshot(tx: &mut impl GenericClient, context: &str) -> Result<Value> {
    Ok(tx.query_opt("SELECT jsonb_build_object('lease',s.id,'provider',s.provider,'state',s.state,
             'connected',s.handle IS NOT NULL,'connection',s.handle,'reason',s.reason,
             'model',a.model,'idle_since',a.idle_start,'eligible_at',a.idle_start+interval '30 minutes',
             'eligible',coalesce(a.idle_start<=now()-interval '30 minutes',false),
             'detached',s.detached,'available',coalesce(s.heartbeat>clock_timestamp()-interval '30 seconds',false),
             'pending',(SELECT count(*) FROM pilot.session_reviews r WHERE r.session_id=s.id AND state='pending'),
             'git',(SELECT g.state FROM pilot.session_git g WHERE g.session_id=s.id ORDER BY g.created DESC LIMIT 1))
            FROM pilot.sessions s JOIN pilot.session_activity a USING(id) WHERE s.context=$1 ORDER BY opened DESC LIMIT 1", &[&context])?
       .map(|r| r.get(0)).unwrap_or_else(||json!({"state":"idle"})))
}

pub(super) fn summary(client: &mut Client) -> Result<Value> {
    Ok(client.query_one("SELECT jsonb_build_object('active',
         coalesce((SELECT jsonb_agg(jsonb_build_object('context',context,'provider',provider,
                'status',state,'connected',handle IS NOT NULL,'model',a.model,'idle_since',a.idle_start,
                'last_check',heartbeat)) FROM pilot.sessions JOIN pilot.session_activity a USING(id) WHERE state<>'closed'),'[]'::jsonb),
         'pending_reviews',(SELECT count(*) FROM pilot.session_reviews WHERE state='pending'),
         'pending_pushes',(SELECT count(*) FROM pilot.session_reviews WHERE kind='git' AND state IN ('approved','claimed','conflict')),
         'usage_today',coalesce((SELECT jsonb_agg(d) FROM
            (SELECT s.context,s.provider,u.model,u.activity,count(*) AS turns,sum(u.input_tokens) AS input,
                    sum(u.output_tokens) AS output,count(*) FILTER(WHERE u.total_tokens IS NULL) AS unknown
             FROM pilot.session_usage u JOIN pilot.sessions s ON s.id=u.session_id
             WHERE u.recorded>=current_date GROUP BY 1,2,3,4) d),'[]'::jsonb))",&[])?.get(0))
}

impl Sessions {
    pub(super) fn authorize(
        &self,
        client: &mut Client,
        claim: Claim,
        starting: bool,
    ) -> Result<Scope> {
        let row = client
            .query_opt(
                CURRENT,
                &[&claim.lease, &claim.pod, &claim.generation, &starting],
            )?
            .context(DENIED)?;
        let context: String = row.get(0);
        let mapping = self.binding(&context, row.get(3))?;
        ensure!(
            mapping.route == "pod" && mapping.generation == claim.generation,
            DENIED
        );
        Ok(Scope {
            claim,
            context,
            provider: row.get(1),
            workspace: row.get(2),
            readonly: mapping.read_only,
            calendar_details: mapping.calendar_details,
            repository: row.get(4),
        })
    }

    pub(super) fn inspect(&self, client: &mut Client, context: &str) -> Result<Value> {
        let mut info = snapshot(client, context)?;
        info["context"] = json!(context);
        info["slots"] = activity::slots(client)?;
        info["capacity"] = json!(self.current()?.config.capacity);
        self.describe(client, context, &mut info)?;
        Ok(info)
    }

    pub(super) fn open(
        &self,
        client: &mut Client,
        context: &str,
        provider: &str,
        takeover: Option<Uuid>,
        switch_from: Option<Uuid>,
        resume: Option<Uuid>,
    ) -> Result<Value> {
        let config = &self.current()?.config;
        let mut tx = client.transaction()?;
        tx.query_one(LOCK, &[])?;
        let mapping = self.mapping(&mut tx, context)?;
        ensure!(
            mapping.route == "pod" && mapping.providers.iter().any(|v| v == provider),
            DENIED
        );
        ensure!(tx.query_opt("SELECT 1 FROM pilot.workspaces w JOIN pilot.contexts c ON c.name=w.context
            CROSS JOIN pilot.live l WHERE w.context=$1 AND w.generation=$2 AND w.route='pod'
            AND $3=ANY(w.providers) AND NOT c.archived AND w.strict=c.gdpr_strict
            AND (NOT c.gdpr_strict OR $3='vibe') AND (l.context_settings->'order') ? w.context
            AND ($3='vibe' OR NOT EXISTS(
                SELECT FROM pilot.messages m JOIN pilot.contexts strict ON strict.gdpr_strict AND strict.name=ANY(m.contexts)
                WHERE w.context=ANY(m.contexts))) FOR SHARE OF c,w",
            &[&context,&mapping.generation,&provider])?.is_some(),DENIED);
        let row=tx.query_opt("SELECT id,provider,state,handle,(heartbeat>clock_timestamp()-interval '25 seconds'
                AND expires>clock_timestamp()) FROM pilot.sessions WHERE context=$1 AND state<>'closed' FOR UPDATE",&[&context])?;
        // A reconnect never starts a workspace, changes provider, or takes
        // another reader's handle, including during an inspect/open race.
        if let Some(expected) = resume {
            ensure!(
                takeover.is_none()
                    && switch_from.is_none()
                    && row
                        .as_ref()
                        .is_some_and(|row| row.get::<_, Uuid>(0) == expected
                            && row.get::<_, &str>(1) == provider
                            && row.get::<_, &str>(2) == "running"
                            && row.get::<_, Option<Uuid>>(3).is_none()
                            && row.get::<_, Option<bool>>(4) == Some(true)),
                "The session changed. Check Session controls."
            );
        }
        let mut ticket = None;
        if let Some(row) = row {
            let lease: Uuid = row.get(0);
            let attached: Option<Uuid> = row.get(3);
            ensure!(
                takeover.is_none() || takeover == attached,
                "Connection changed. Refresh first."
            );
            if row.get::<_, &str>(1) == provider
                && row.get::<_, &str>(2) == "running"
                && row.get::<_, Option<bool>>(4) == Some(true)
                && (attached.is_none() || takeover == attached)
            {
                let key = Uuid::new_v4();
                tx.execute("DELETE FROM pilot.session_tickets WHERE session_id=$1 AND expires<=clock_timestamp()",&[&lease])?;
                ensure!(
                    tx.query_one(
                        "SELECT count(*)<6 FROM pilot.session_tickets WHERE session_id=$1",
                        &[&lease]
                    )?
                    .get::<_, bool>(0),
                    "Too many pending attach requests"
                );
                tx.execute("INSERT INTO pilot.session_tickets(digest,session_id,expected_handle) VALUES($1,$2,$3)",
                    &[&hash(key.as_bytes()),&lease,&attached])?;
                ticket = Some(key);
            }
        } else {
            // Maintenance can refuse new leases without revoking an
            // existing healthy attachment. The operator uses the same lock.
            ensure!(
                tx.query_opt(
                    "SELECT FROM pilot.workspace_installation WHERE paused OR launch_hold FOR SHARE",
                    &[],
                )?
                .is_none(),
                "Starting new sessions is paused for maintenance."
            );
            ensure!(takeover.is_none(), "Session changed. Refresh first.");
            if let Some(last) = tx.query_opt(
                "SELECT id,provider FROM pilot.sessions WHERE context=$1 ORDER BY opened DESC LIMIT 1",
                &[&context],
            )? {
                ensure!(last.get::<_, &str>(1)==provider || switch_from==Some(last.get::<_,Uuid>(0)),
                        "Confirm the provider change in Session controls first.");
            }
            if !activity::capacity(&mut tx, config.capacity)? {
                let info =
                    activity::request(&mut tx, context, mapping.generation, config.capacity)?;
                tx.commit()?;
                return Ok(info);
            }
            tx.execute(
                "DELETE FROM pilot.session_demand WHERE context=$1",
                &[&context],
            )?;
            let id = Uuid::new_v4();
            tx.execute("INSERT INTO pilot.sessions(id,context,generation,provider,state) VALUES($1,$2,$3,$4,'starting')",
                &[&id,&context,&mapping.generation,&provider])?;
            tx.execute(
                "INSERT INTO pilot.session_events VALUES($1,$2,clock_timestamp(),'open')",
                &[&Uuid::new_v4(), &id],
            )?;
        }
        let mut value = snapshot(&mut tx, context)?;
        if let Some(key) = ticket {
            value["ticket"] = json!(key);
        }
        tx.commit()?;
        Ok(value)
    }

    pub(super) fn manage(&self, client: &mut Client, action: Manager) -> Result<Value> {
        match action {
            Manager::Sync { pressure } => self.sync(client, pressure),
            Manager::Reclaim {
                claim,
                key,
                observation,
                pressure,
            } => self.reclaim(client, claim, key, observation, pressure),
            Manager::Volume {
                workspace,
                revision,
                evidence,
            } => {
                let mut tx = client.transaction()?;
                tx.query_one(LOCK, &[])?;
                provision::bound_volume(&mut tx, workspace, revision, &evidence)?;
                tx.commit()?;
                Ok(json!({"ok":true}))
            }
            Manager::Register {
                workspace,
                revision,
                namespace,
            } => self.register(client, workspace, revision, namespace),
            Manager::Provider { provider, status } => {
                ensure!(
                    matches!(provider.as_str(), "codex" | "vibe")
                        && matches!(
                            status.as_str(),
                            "ready" | "sign_in_required" | "unavailable"
                        ),
                    DENIED
                );
                client.execute(
                    "INSERT INTO pilot.session_providers(provider,status) VALUES($1,$2)
                    ON CONFLICT(provider) DO UPDATE SET status=$2,checked=clock_timestamp()",
                    &[&provider, &status],
                )?;
                Ok(json!({"ok":true}))
            }
            Manager::Bind { lease, pod, epoch } => {
                let _ = self.current()?;
                ensure!(
                    !epoch.is_nil()
                        && !pod.is_nil()
                        && client.execute(
                            "UPDATE pilot.sessions
                    SET pod=$2,epoch=$3,heartbeat=clock_timestamp()
                    WHERE id=$1 AND state='starting' AND (pod IS NULL OR (pod=$2 AND epoch=$3))
                    AND expires>clock_timestamp()",
                            &[&lease, &pod, &epoch]
                        )? == 1,
                    DENIED
                );
                Ok(json!({"bound":true}))
            }
            Manager::Heartbeat {
                claim,
                ready,
                epoch,
                observation,
            } => {
                let mut tx = client.transaction()?;
                ensure!(epoch.is_some() || !self.dynamic(), DENIED);
                tx.query_opt(
                    CURRENT,
                    &[&claim.lease, &claim.pod, &claim.generation, &true],
                )?
                .context(DENIED)?;
                ensure!(tx.execute("UPDATE pilot.sessions SET heartbeat=clock_timestamp(),
                    expires=CASE WHEN $4 THEN clock_timestamp()+interval '30 seconds' ELSE expires END,
                    state=CASE WHEN $4 THEN 'running' ELSE state END
                    WHERE id=$1 AND pod=$2 AND generation=$3 AND state IN ('starting','running')
                    AND expires>clock_timestamp() AND (state='starting' OR $4) AND ($5::uuid IS NULL OR epoch=$5)",
                    &[&claim.lease,&claim.pod,&claim.generation,&ready,&epoch])?==1,DENIED);
                if let Some(observation) = observation {
                    activity::observe(&mut tx, claim.lease, observation)?;
                }
                tx.commit()?;
                Ok(json!({"alive":true}))
            }
            Manager::Drain { lease, reason } => {
                ensure!(
                    matches!(
                        reason.as_str(),
                        "missing"
                            | "unavailable"
                            | "expired"
                            | "revoked"
                            | "sign_in_required"
                            | "version_unsupported"
                            | "renewal_uncertain"
                            | "policy_changed"
                            | "conflict"
                            | "stopped"
                            | "quarantine"
                            | "storage_limit"
                    ),
                    DENIED
                );
                client.execute(
                    "UPDATE pilot.sessions SET state='draining',reason=$2,handle=NULL
                    WHERE id=$1 AND state IN ('starting','running')",
                    &[&lease, &reason],
                )?;
                Ok(json!({"draining":true}))
            }
            Manager::Closed { lease, pod } => {
                ensure!(
                    client.execute(
                        "UPDATE pilot.sessions SET state='closed'
                    WHERE id=$1 AND pod IS NOT DISTINCT FROM $2 AND state IN ('draining','closed')",
                        &[&lease, &pod]
                    )? == 1,
                    DENIED
                );
                Ok(json!({"closed":true}))
            }
            Manager::Ticket { ticket } => {
                let _ = self.current()?;
                let mut tx = client.transaction()?;
                let row=tx.query_opt("DELETE FROM pilot.session_tickets WHERE digest=$1 AND expires>clock_timestamp()
                    RETURNING session_id,expected_handle",&[&hash(ticket.as_bytes())])?.context(DENIED)?;
                let lease: Uuid = row.get(0);
                let old: Option<Uuid> = row.get(1);
                let handle = Uuid::new_v4();
                let result=tx.query_opt("UPDATE pilot.sessions s SET handle=$3,detached=NULL,verified=clock_timestamp(),idle_key=gen_random_uuid()
                    FROM pilot.workspaces w JOIN pilot.contexts c ON c.name=w.context
                    WHERE s.id=$1 AND s.handle IS NOT DISTINCT FROM $2
                      AND s.context=w.context AND s.generation=w.generation AND s.state='running'
                      AND w.route='pod' AND NOT c.archived AND s.heartbeat>clock_timestamp()-interval '25 seconds'
                      AND c.gdpr_strict=w.strict AND (NOT w.strict OR s.provider='vibe') AND s.expires>clock_timestamp()
                    RETURNING jsonb_build_object('lease',s.id,'pod',s.pod,'generation',s.generation,
                            'workspace',w.workspace,'provider',s.provider,'handle',s.handle)",&[&lease,&old,&handle])?;
                tx.execute(
                    "DELETE FROM pilot.session_tickets WHERE session_id=$1",
                    &[&lease],
                )?;
                tx.commit()?;
                Ok(result.context(DENIED)?.get(0))
            }
            Manager::Verify { claim, handle } => {
                self.authorize(client, claim, false)?;
                ensure!(
                    client
                        .query_opt(
                            "UPDATE pilot.sessions SET verified=clock_timestamp() WHERE id=$1 AND handle=$2 RETURNING 1",
                            &[&claim.lease, &handle]
                        )?
                        .is_some(),
                    DENIED
                );
                Ok(json!({"ok":true}))
            }
            Manager::Detach { lease, handle } => {
                client.execute("UPDATE pilot.sessions SET handle=NULL,detached=clock_timestamp() WHERE id=$1 AND handle=$2",&[&lease,&handle])?;
                Ok(json!({"detached":true}))
            }
        }
    }

    fn sync(&self, client: &mut Client, pressure: bool) -> Result<Value> {
        let valid = self.current().is_ok();
        let mut tx = client.transaction()?;
        tx.query_one(LOCK, &[])?;
        tx.execute("UPDATE pilot.sessions s SET state='draining',reason='expired',handle=NULL
            WHERE state IN ('starting','running') AND (NOT $1 OR expires<=clock_timestamp()
            OR (state='starting' AND (opened<clock_timestamp()-interval '2 minutes' OR EXISTS(SELECT FROM pilot.workspace_installation WHERE paused OR launch_hold)))
            OR NOT EXISTS(SELECT FROM pilot.workspaces w JOIN pilot.contexts c ON c.name=w.context
                WHERE s.context=w.context AND w.route='pod' AND w.generation=s.generation
                AND s.provider=ANY(w.providers)
                AND EXISTS(SELECT FROM pilot.live l WHERE (l.context_settings->'order') ? w.context)
                AND (s.provider='vibe' OR NOT EXISTS(
                    SELECT FROM pilot.messages m JOIN pilot.contexts strict ON strict.gdpr_strict AND strict.name=ANY(m.contexts)
                    WHERE s.context=ANY(m.contexts)))
                AND NOT c.archived AND c.gdpr_strict=w.strict AND (NOT c.gdpr_strict OR s.provider='vibe')))",&[&valid])?;
        tx.execute("UPDATE pilot.session_reviews SET state='expired' WHERE state='pending' AND expires<=clock_timestamp()", &[])?;
        tx.execute(
            "DELETE FROM pilot.session_tickets WHERE expires<=clock_timestamp()",
            &[],
        )?;
        tx.execute(
            "DELETE FROM pilot.session_lookups WHERE expires<=clock_timestamp()",
            &[],
        )?;
        tx.execute(
            "DELETE FROM pilot.session_events WHERE created<clock_timestamp()-interval '30 days'",
            &[],
        )?;
        tx.execute("UPDATE pilot.sessions SET handle=NULL,detached=clock_timestamp()
            WHERE state='running' AND handle IS NOT NULL AND verified<clock_timestamp()-interval '30 seconds'", &[])?;
        tx.execute(
            "DELETE FROM pilot.session_demand WHERE expires<=clock_timestamp()",
            &[],
        )?;
        if self.dynamic() {
            registry::activate(&mut tx)?;
        }
        let reclaim = activity::candidate(
            &mut tx,
            self.0.as_ref().context(DENIED)?.config.capacity,
            pressure,
        )?;
        let states=tx.query("SELECT jsonb_build_object('lease',s.id,'generation',s.generation,'provider',s.provider,
                'workspace',w.workspace,'pod',s.pod,'state',s.state,'epoch',s.epoch,'handle',s.handle,
                'checkpoint',w.repository IS NOT NULL AND NOT coalesce((w.policy->>'read_only')::boolean,false)
                    AND coalesce(s.id=$1,false),
                'reclaim',CASE WHEN s.id=$1 THEN $2::uuid END)
            FROM pilot.sessions s JOIN pilot.workspaces w USING(context) WHERE s.state<>'closed'",
             &[&reclaim.map(|x|x.0), &reclaim.map(|x|x.1)])?
            .into_iter().map(|r|r.get::<_,Value>(0)).collect::<Vec<_>>();
        let mut result = json!({"sessions":states});
        if self.dynamic() {
            self.registry(&mut tx, &mut result)?;
        }
        tx.commit()?;
        self.cleanup(client)?;
        Ok(result)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Usage {
    turn: String,
    activity: Option<String>,
    model: String,
    effort: Option<String>,
    usage: Counters,
}
#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Counters {
    input_tokens: Option<i64>,
    output_tokens: Option<i64>,
    cached_input_tokens: Option<i64>,
    reasoning_output_tokens: Option<i64>,
    total_tokens: Option<i64>,
}
impl Usage {
    pub fn save(self, client: &mut Client, scope: &Scope) -> Result<Value> {
        let valid = |s: &str| {
            !s.is_empty()
                && s.len() <= 128
                && s.bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"-_:./".contains(&c))
        };
        let c = self.usage;
        let activity = self.activity.as_deref().unwrap_or("conversation");
        ensure!(
            valid(&self.turn)
                && matches!(activity, "conversation" | "title")
                && valid(&self.model)
                && self.effort.as_deref().is_none_or(valid)
                && [
                    c.input_tokens,
                    c.output_tokens,
                    c.cached_input_tokens,
                    c.reasoning_output_tokens,
                    c.total_tokens
                ]
                .into_iter()
                .flatten()
                .all(|n| (0..=1_000_000_000).contains(&n)),
            "Invalid counters"
        );
        let mut tx = client.transaction()?;
        current(&mut tx, scope.claim)?;
        let values: &[&(dyn postgres::types::ToSql + Sync)] = &[
            &scope.claim.lease,
            &self.turn,
            &self.model,
            &self.effort,
            &c.input_tokens,
            &c.output_tokens,
            &c.cached_input_tokens,
            &c.reasoning_output_tokens,
            &c.total_tokens,
            &activity,
        ];
        let changed=tx.execute("INSERT INTO pilot.session_usage(session_id,turn,model,effort,input_tokens,output_tokens,cached_tokens,reasoning_tokens,total_tokens,activity)
            SELECT $1,$2,$3,$4,$5,$6,$7,$8,$9,$10
            WHERE (SELECT count(*) FROM pilot.session_usage WHERE session_id=$1 AND recorded>now()-interval '8 hours')<4096
            ON CONFLICT DO NOTHING",values)?;
        if changed == 0 {
            ensure!(tx.query_opt("SELECT 1 FROM pilot.session_usage WHERE session_id=$1 AND turn=$2
                AND (model,effort,input_tokens,output_tokens,cached_tokens,reasoning_tokens,total_tokens,activity)
                    IS NOT DISTINCT FROM ($3,$4,$5,$6,$7,$8,$9,$10)",values)?.is_some(),
                "Conflicting or excessive session counters");
        }
        tx.commit()?;
        Ok(json!({"recorded":true}))
    }
}
