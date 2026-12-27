//! Database-backed context bindings. Only installation policy is static. A
//! catalog save and its durable provisioning request share one transaction.
use super::*;
use postgres::Transaction;

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct Installation {
    pub paused: bool,
    pub launch_hold: bool,
    pub providers: Option<Vec<String>>,
    pub automatic: bool,
    // Independent of enrolling new contexts. Existing installations require
    // the reader's decision until the operator explicitly changes this policy.
    pub git_auto_push: bool,
    pub legacy: Vec<String>,
    prepare: Vec<String>,
    disabled: Vec<String>,
    owner: Option<String>,
    writers: usize,
    adopt: BTreeMap<String, Adoption>,
}

impl Config {
    pub(super) fn git_push_policy(&self) -> &'static str {
        if self.installation.as_ref().is_some_and(|i| i.git_auto_push) {
            "automatic"
        } else {
            "review"
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Adoption {
    workspace: Uuid,
    generation: Uuid,
    resources: Vec<provision::Evidence>,
    writer: Option<String>,
    replace_repository: Option<String>,
}

fn valid_account(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 64
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
}

pub(super) fn configure(
    tx: &mut Transaction,
    catalog: &[Policy],
    installation: &Installation,
) -> Result<()> {
    let i = installation;
    // Automatic enrollment is the cutover. The installation lock is held
    // across this check and the upsert. A stale transition file must never
    // restore access to an archived shared conversation, even while paused.
    ensure!(
        if i.automatic {
            i.legacy.is_empty()
        } else {
            tx.query_opt(
                "SELECT FROM pilot.workspace_installation WHERE automatic",
                &[],
            )?
            .is_none()
        },
        "Shared sessions have retired. Restore automatic enrollment."
    );
    let enabled = i
        .providers
        .clone()
        .unwrap_or_else(|| vec!["codex".into(), "vibe".into()]);
    ensure!(
        enabled
            .iter()
            .all(|v| matches!(v.as_str(), "codex" | "vibe"))
            && enabled.iter().collect::<HashSet<_>>().len() == enabled.len(),
        "Invalid session provider set"
    );
    let mut disabled = i.disabled.clone();
    for p in catalog {
        if !p.has("Session") && !disabled.contains(&p.name) {
            disabled.push(p.name.clone());
        }
    }
    ensure!(
        i.legacy
            .iter()
            .all(|n| catalog.iter().any(|p| &p.name == n && p.has("Session"))
                && !disabled.contains(n))
            && i.legacy.iter().collect::<HashSet<_>>().len() == i.legacy.len(),
        "Only explicitly enabled contexts can use the transition service"
    );
    ensure!(
        i.writers <= 64
            && i.owner.as_deref().is_none_or(valid_account)
            && (i.writers == 0 || i.owner.is_some()),
        "Invalid Git installation"
    );
    // These are preinstalled mTLS slot identities, not Gitea users. Key pairs
    // are generated in their private volumes only after permanent assignment.
    let names: Vec<_> = (0..i.writers).map(|id| format!("writer-{id:02}")).collect();
    tx.execute("INSERT INTO pilot.workspace_writers(writer) SELECT unnest($1::text[]) ON CONFLICT DO NOTHING",&[&names])?;
    ensure!(
        tx.query_opt(
            "SELECT FROM pilot.workspace_writers WHERE NOT writer=ANY($1) LIMIT 1",
            &[&names]
        )?
        .is_none(),
        "Missing registered Git worker"
    );
    ensure!(tx.execute("INSERT INTO pilot.workspace_installation(paused,automatic,legacy,prepare,disabled,owner,launch_hold,providers)
        VALUES($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT(singleton) DO UPDATE SET paused=$1,launch_hold=$7,providers=$8,
          automatic=$2,legacy=$3,prepare=$4,disabled=$5,owner=$6
        WHERE pilot.workspace_installation.owner IS NULL OR pilot.workspace_installation.owner=$6",
        &[&i.paused,&i.automatic,&i.legacy,&i.prepare,&disabled,&i.owner,&i.launch_hold,&enabled])?==1,"Git owner changed");
    if !i.git_auto_push {
        // A rollback revokes unsent automatic jobs. A worker that had already
        // claimed one may have reached the remote before the restart.
        tx.execute(
            "UPDATE pilot.session_reviews
             SET state=CASE WHEN state='claimed' THEN 'uncertain' ELSE 'expired' END
             WHERE kind='git' AND details->>'authorization'='automatic'
             AND state IN ('approved','claimed')",
            &[],
        )?;
    }
    // Upgrades must adopt known, previously populated claims explicitly.
    // Initial installs have no rows. Never synthesize a replacement UUID.
    for row in tx.query("SELECT w.context,w.workspace,w.generation,w.repository FROM pilot.workspaces w
        LEFT JOIN pilot.workspace_intents i USING(workspace) WHERE i.workspace IS NULL FOR UPDATE OF w",&[])?{
        let name:String=row.get(0);
        let id:Uuid=row.get(1);
        let prior=i.adopt.get(&name).context("Existing workspace requires a verified adoption inventory")?;
        ensure!(prior.workspace==id && prior.generation==row.get::<_,Uuid>(2)
          && !i.legacy.contains(&name) && tx.query_opt("SELECT FROM pilot.sessions WHERE context=$1 AND state<>'closed'",
          &[&name])?.is_none(),"Drain and verify the previous workspace before adoption");
        ensure_clear(tx,&name)?;
        tx.execute("INSERT INTO pilot.workspace_intents(workspace,desired) VALUES($1,'active')",&[&id])?;
        for entry in &prior.resources {provision::record(tx,id,entry)?;}
        provision::complete_inventory(tx,id,true)?;
        let old=row.get::<_,Option<String>>(3);
        ensure!(old==prior.replace_repository, "Confirm the previous repository before adopting the local store");
        if old.is_some() {
            ensure!(tx.query_opt("SELECT FROM pilot.session_reviews r JOIN pilot.session_git g USING(id)
                WHERE g.workspace=$1 AND r.state IN ('pending','complete','approved','claimed','uncertain')",
                &[&id])?.is_none(),"Reconcile review and remote history before changing the trial destination");
            let owner=i.owner.as_deref().context("Missing repository owner")?;
            ensure!(tx.execute("UPDATE pilot.workspace_writers SET workspace=$1,repository=$2,
                       setup_key=gen_random_uuid(),state='reserved' WHERE writer=$3 AND state='spare'",
                &[&id,&format!("{owner}/ws-{}",id.simple()),&prior.writer])?==1,"Verify the existing checkpoint store");
            tx.execute("UPDATE pilot.workspaces SET repository=NULL WHERE workspace=$1",&[&id])?;
        }
        tx.execute("UPDATE pilot.workspaces SET route='disabled' WHERE workspace=$1",&[&id])?;
    }
    for (name, prior) in &i.adopt {
        ensure!(
            tx.query_opt(
                "SELECT FROM pilot.workspaces WHERE context=$1 AND workspace=$2",
                &[name, &prior.workspace]
            )?
            .is_some(),
            "Adoption inventory does not match the database"
        );
    }
    enroll(tx)?;
    Ok(())
}

pub(in super::super) fn ensure_clear(tx: &mut impl GenericClient, context: &str) -> Result<()> {
    ensure!(tx.query_opt("SELECT FROM pilot.sessions s WHERE s.context=$1 AND
        (EXISTS(SELECT FROM pilot.session_reviews r WHERE r.session_id=s.id AND r.state IN ('approved','claimed','uncertain'))
        OR EXISTS(SELECT FROM pilot.session_git g WHERE g.session_id=s.id AND g.state IN ('queued','claiming'))) LIMIT 1",
        &[&context])?.is_none(),"Reconcile outstanding writes before changing this workspace");
    Ok(())
}

pub(in super::super) fn enroll(tx: &mut Transaction) -> Result<()> {
    let Some(policy) = tx.query_opt(
        "SELECT automatic,legacy,prepare,disabled,providers FROM pilot.workspace_installation",
        &[],
    )?
    else {
        return Ok(());
    };
    tx.query_one(LOCK, &[])?;
    let automatic: bool = policy.get(0);
    let legacy: Vec<String> = policy.get(1);
    let prepare: Vec<String> = policy.get(2);
    let disabled: Vec<String> = policy.get(3);
    let enabled: Vec<String> = policy.get(4);
    for row in tx.query(
        "SELECT c.name,c.gdpr_strict FROM pilot.contexts c CROSS JOIN pilot.live l
        WHERE NOT c.archived AND c.name<>'briefing' AND ((l.context_settings->'order') ? c.name
        OR l.context_settings IS NULL) ORDER BY c.name",
        &[],
    )? {
        let name: String = row.get(0);
        let strict: bool = row.get(1);
        let providers: Vec<&str> = ["codex", "vibe"]
            .into_iter()
            .filter(|&v| (!strict || v == "vibe") && enabled.iter().any(|e| e == v))
            .collect();
        let shared = legacy.contains(&name);
        let desired = if disabled.contains(&name) || providers.is_empty() {
            "disabled"
        } else if automatic || prepare.contains(&name) || policy_active(tx, &name)? {
            "active"
        } else {
            "staged"
        };
        let row = tx.query_opt(
            "SELECT w.workspace,w.strict,w.route,i.desired,w.providers,w.generation
            FROM pilot.workspaces w JOIN pilot.workspace_intents i USING(workspace)
            WHERE context=$1 FOR UPDATE OF i,w",
            &[&name],
        )?;
        let route = if shared { "legacy" } else { "disabled" };
        if let Some(previous) = row {
            let id: Uuid = previous.get(0);
            let before: bool = previous.get(1);
            let old: &str = previous.get(2);
            let state: &str = previous.get(3);
            // Do not widen access to retained data on a privacy downgrade.
            ensure!(
                !before || strict || desired == "disabled",
                "Review retained strict workspace data before enabling this route"
            );
            let providers_changed =
                before != strict || previous.get::<_, Vec<String>>(4) != providers;
            let route_changed = shared != (old == "legacy");
            if state == desired && !providers_changed && !route_changed {
                continue;
            }
            ensure!(
                !shared || old != "pod",
                "Disable and drain the isolated workspace before restoring a shared route"
            );
            ensure_clear(tx, &name)?;
            let generation = Uuid::new_v4();
            tx.execute(
                "UPDATE pilot.sessions SET state='draining',handle=NULL,reason='policy_changed'
                WHERE context=$1 AND state IN ('starting','running')",
                &[&name],
            )?;
            tx.execute(
                "UPDATE pilot.workspaces SET route=$2,generation=$3,providers=$4,
                    strict=$5,changed_at=clock_timestamp() WHERE workspace=$1",
                &[&id, &route, &generation, &providers, &(before || strict)],
            )?;
            tx.execute("UPDATE pilot.workspace_intents SET revision=revision+1,desired=$2,
                phase=CASE WHEN phase='blocked' THEN 'blocked' WHEN $2='active' THEN 'preparing' ELSE $2 END,
                attempt=NULL,deadline=NULL,retries=0,retry_at=clock_timestamp()
                WHERE workspace=$1",&[&id,&desired])?;
        } else {
            let id = Uuid::new_v4();
            tx.execute("INSERT INTO pilot.workspaces(context,workspace,generation,route,providers,strict,policy)
                        VALUES($1,$2,gen_random_uuid(),$3,$4,$5,'{}')",
                        &[&name,&id,&route,&providers,&strict])?;
            tx.execute(
                "INSERT INTO pilot.workspace_intents(workspace,desired,phase)
                VALUES($1,$2,CASE WHEN $2='active' THEN 'preparing' ELSE $2 END)",
                &[&id, &desired],
            )?;
        }
    }
    Ok(())
}

fn policy_active(tx: &mut Transaction, name: &str) -> Result<bool> {
    Ok(tx
        .query_opt(
            "SELECT FROM pilot.workspace_intents i JOIN pilot.workspaces w USING(workspace)
        WHERE w.context=$1 AND i.desired='active'",
            &[&name],
        )?
        .is_some())
}

pub(super) const MAPPING: &str =
    "w.policy || jsonb_build_object('workspace',w.workspace,'generation',w.generation,
    'route',w.route,'providers',w.providers,'repository',w.repository)";

impl Sessions {
    pub(in super::super) fn dynamic(&self) -> bool {
        self.0.as_ref().is_some_and(|s| s.config.version == 2)
    }

    pub(super) fn binding(&self, context: &str, value: Value) -> Result<Mapping> {
        let config = &self.current()?.config;
        if !self.dynamic() {
            ensure!(
                json!(config.contexts.get(context).context(DENIED)?) == value,
                DENIED
            );
        }
        Ok(serde_json::from_value(value)?)
    }

    pub(super) fn mapping(&self, tx: &mut impl GenericClient, context: &str) -> Result<Mapping> {
        let row = tx
            .query_opt(
                &format!("SELECT {MAPPING} FROM pilot.workspaces w WHERE w.context=$1"),
                &[&context],
            )?
            .context(DENIED)?;
        self.binding(context, row.get(0))
    }

    pub(super) fn describe(
        &self,
        tx: &mut impl GenericClient,
        context: &str,
        info: &mut Value,
    ) -> Result<()> {
        ensure!(db::context(tx, context)?, DENIED);
        let map = self.mapping(tx, context)?;
        info["providers"] = json!(map.providers);
        info["route"] = json!(map.route);
        if self.dynamic() {
            let row=tx.query_one("SELECT jsonb_build_object('phase',i.phase,'problem',CASE WHEN cardinality(w.providers)=0 THEN 'no_eligible_provider' ELSE i.problem END,'launch_hold',p.launch_hold OR p.paused,'revision',i.revision,
                    'retry_at',CASE WHEN i.phase='failed' THEN i.retry_at END,
                    'git',CASE WHEN p.owner IS NULL THEN 'disabled' WHEN w.repository IS NOT NULL AND g.state='ready' THEN 'ready'
                       WHEN g.state='blocked' THEN 'blocked' ELSE 'pending' END,
                    'repository',w.repository,'transfer',i.transferred=i.revision,'catalog_revision',p.revision)
                FROM pilot.workspaces w JOIN pilot.workspace_intents i USING(workspace)
                LEFT JOIN pilot.workspace_writers g USING(workspace)
                CROSS JOIN pilot.workspace_installation p WHERE w.context=$1", &[&context])?;
            info["workspace"] = row.get(0);
            info["workspace"]["push_policy"] = json!(self.current()?.config.git_push_policy());
            info["sign_in"]=tx.query_one("SELECT coalesce(jsonb_object_agg(provider,CASE WHEN checked>now()-interval '2 minutes'
                THEN status ELSE 'unknown' END),'{}') FROM pilot.session_providers v JOIN pilot.workspace_installation p ON v.provider=ANY(p.providers)",&[])?.get(0);
        }
        Ok(())
    }

    pub(super) fn registry(&self, tx: &mut impl GenericClient, info: &mut Value) -> Result<()> {
        let rev: i64 = tx
            .query_one("SELECT revision FROM pilot.workspace_installation", &[])?
            .get(0);
        let items:Value=tx.query_one("SELECT coalesce(jsonb_agg(jsonb_build_object(
            'workspace',w.workspace,'generation',w.generation,'revision',i.revision,'providers',w.providers,
            'namespace',ns.identity,'register',i.desired='active' AND i.completed=i.revision AND i.registered<>i.revision
                AND i.phase='registering' AND NOT EXISTS(SELECT FROM pilot.sessions s WHERE s.context=w.context AND s.state<>'closed'),
            'claims',coalesce((SELECT jsonb_object_agg(resource,jsonb_build_object('uid',identity,'volume',volume))
                 FROM pilot.workspace_resources r WHERE r.workspace=w.workspace AND r.resource IN
                 ('workspace','codex-history','vibe-history')),'{}'))
            ORDER BY w.workspace),'[]')
            FROM pilot.workspaces w JOIN pilot.workspace_intents i USING(workspace)
            LEFT JOIN pilot.workspace_resources ns ON ns.workspace=w.workspace AND ns.resource='namespace'
            WHERE (i.desired='active' AND i.completed=i.revision AND i.phase IN ('ready','registering'))
            OR EXISTS (SELECT FROM pilot.sessions s WHERE s.context=w.context AND s.state<>'closed')",&[])?.get(0);
        info["registry"] = json!({"complete":true,"revision":rev,"count":items.as_array().unwrap().len(),"workspaces":items});
        Ok(())
    }

    pub(super) fn register(
        &self,
        client: &mut Client,
        workspace: Uuid,
        revision: i64,
        namespace: Uuid,
    ) -> Result<Value> {
        ensure!(self.dynamic(), DENIED);
        let mut tx = client.transaction()?;
        tx.query_one(LOCK, &[])?;
        ensure!(tx.execute("UPDATE pilot.workspace_intents i SET registered=$2
          WHERE workspace=$1 AND revision=$2 AND completed=$2 AND desired='active' AND phase IN ('registering','ready')
          AND EXISTS(SELECT FROM pilot.workspace_resources r WHERE r.workspace=$1 AND resource='namespace' AND identity=$3)
          AND NOT EXISTS(SELECT FROM pilot.workspace_installation WHERE paused)",&[&workspace,&revision,&namespace])?==1,DENIED);
        activate(&mut tx)?;
        tx.commit()?;
        Ok(json!({"ok":true}))
    }
}

pub(super) fn activate(tx: &mut impl GenericClient) -> Result<()> {
    tx.execute("UPDATE pilot.workspace_intents i SET phase='ready'
        WHERE i.desired='active' AND completed=revision AND transferred=revision AND registered=revision
        AND phase='registering' AND NOT EXISTS(SELECT FROM pilot.workspace_installation WHERE paused)",&[])?;
    tx.execute("UPDATE pilot.workspaces w SET route='pod',changed_at=clock_timestamp()
        FROM pilot.workspace_intents i,pilot.contexts c,pilot.workspace_installation p
        WHERE i.workspace=w.workspace AND w.route='disabled' AND i.phase='ready' AND i.desired='active'
        AND NOT w.context=ANY(p.legacy) AND NOT p.paused AND c.name=w.context AND NOT c.archived
        AND c.gdpr_strict=w.strict AND NOT EXISTS(SELECT FROM pilot.sessions s WHERE s.context=w.context AND s.state<>'closed')",&[])?;
    tx.execute("WITH slots AS (SELECT writer,row_number() OVER (ORDER BY writer) AS n
         FROM pilot.workspace_writers WHERE state='spare'),
      pending AS (SELECT i.workspace,p.owner,row_number() OVER (ORDER BY i.last_checked,i.workspace) AS n
         FROM pilot.workspace_intents i CROSS JOIN pilot.workspace_installation p WHERE
         i.desired='active' AND i.phase IN ('ready','registering') AND NOT p.paused AND p.owner IS NOT NULL
         AND NOT EXISTS(SELECT FROM pilot.workspace_writers g WHERE g.workspace=i.workspace))
      UPDATE pilot.workspace_writers g SET workspace=n.workspace,state='reserved',
          setup_key=gen_random_uuid(),repository=n.owner||'/ws-'||replace(n.workspace::text,'-','')
          FROM pending n JOIN slots s USING(n) WHERE g.writer=s.writer AND g.state='spare'",&[])?;
    tx.execute("UPDATE pilot.workspaces w SET repository=g.repository FROM pilot.workspace_writers g
        WHERE g.workspace=w.workspace AND g.state='ready' AND w.repository IS NULL
          AND NOT EXISTS(SELECT FROM pilot.sessions s WHERE s.context=w.context AND s.state<>'closed')",&[])?;
    Ok(())
}

impl Sessions {
    pub(in super::super) fn bindings(&self, tx: &mut impl GenericClient) -> Result<Value> {
        // One snapshot for the whole bar. A missing row is never a shared route.
        Ok(tx.query_one("SELECT jsonb_build_object(
            'revision',jsonb_build_array(p.revision,l.settings_revision),
            'routes',coalesce((SELECT jsonb_object_agg(w.context,jsonb_build_object(
                'route',w.route,'providers',w.providers,
                'workspace',jsonb_build_object('phase',i.phase,'problem',CASE WHEN cardinality(w.providers)=0 THEN 'no_eligible_provider' ELSE i.problem END,'launch_hold',p.launch_hold OR p.paused,
                    'git',CASE WHEN p.owner IS NULL THEN 'disabled' WHEN g.state='ready' AND w.repository IS NOT NULL THEN 'ready'
                     WHEN g.state='blocked' THEN 'blocked' ELSE 'pending' END,
                    'transfer',i.transferred=i.revision)))
               FROM pilot.workspaces w JOIN pilot.workspace_intents i USING(workspace)
               LEFT JOIN pilot.workspace_writers g USING(workspace)
               JOIN pilot.contexts c ON c.name=w.context WHERE NOT c.archived AND w.strict=c.gdpr_strict),'{}'),
            'uploads',coalesce((SELECT jsonb_agg(w.context ORDER BY w.context) FROM pilot.workspaces w
                JOIN pilot.workspace_intents i USING(workspace) JOIN pilot.contexts c ON c.name=w.context
                WHERE NOT c.archived AND (w.route='legacy' OR (i.desired='active'
                    AND i.phase<>'blocked' AND i.transferred=i.revision))),'[]'))
            FROM pilot.workspace_installation p CROSS JOIN pilot.live l",&[])?.get(0))
    }
}

impl Sessions {
    // These calls are available only on the publication socket mounted in
    // the file runtime. No file paths or arbitrary filesystem commands.
    pub(in super::super) fn transfers(&self, client: &mut Client) -> Result<Value> {
        ensure!(self.dynamic(), DENIED);
        Ok(client
            .query_one(
                "SELECT coalesce(jsonb_agg(jsonb_build_object('context',w.context,
            'workspace',w.workspace,'revision',i.revision,'ready',i.transferred=i.revision,
            'existing',i.transferred>0) ORDER BY w.context),'[]')
            FROM pilot.workspaces w JOIN pilot.workspace_intents i USING(workspace)
            JOIN pilot.contexts c ON c.name=w.context CROSS JOIN pilot.live l
            WHERE (i.desired='active' OR w.route='legacy') AND i.phase<>'blocked'
              AND NOT c.archived AND (l.context_settings->'order') ? w.context",
                &[],
            )?
            .get(0))
    }

    pub(in super::super) fn transfer_ready(
        &self,
        client: &mut Client,
        context: &str,
        workspace: Uuid,
        revision: i64,
    ) -> Result<Value> {
        ensure!(self.dynamic(), DENIED);
        let mut tx = client.transaction()?;
        tx.query_one(LOCK, &[])?;
        ensure!(
            tx.execute(
                "UPDATE pilot.workspace_intents i SET transferred=$3
            FROM pilot.workspaces w JOIN pilot.contexts c ON c.name=w.context
            WHERE w.context=$1 AND w.workspace=$2 AND i.workspace=w.workspace AND i.revision=$3
            AND (i.desired='active' OR w.route='legacy') AND i.phase<>'blocked' AND NOT c.archived",
                &[&context, &workspace, &revision]
            )? == 1,
            DENIED
        );
        activate(&mut tx)?;
        tx.commit()?;
        Ok(json!({"ok":true}))
    }

    pub(in super::super) fn usage_report(
        &self,
        client: &mut Client,
        since: i64,
        context: &str,
        model: &str,
    ) -> Result<Value> {
        ensure!(
            self.dynamic() && since >= 0 && context.len() <= 64 && model.len() <= 128,
            DENIED
        );
        Ok(client.query_one("SELECT coalesce(jsonb_agg(rows),'[]') FROM
            (SELECT s.context,s.provider,u.model,count(*) AS turns,sum(u.input_tokens) AS input,
               sum(u.output_tokens) AS output,sum(u.cached_tokens) AS cached,sum(u.total_tokens) AS total,
               count(*) FILTER(WHERE u.total_tokens IS NULL) AS unknown
             FROM pilot.session_usage u JOIN pilot.sessions s ON s.id=u.session_id
             WHERE u.recorded>=to_timestamp($1::bigint) AND ($2='' OR s.context=$2) AND
             ($3='' OR strpos('-'||lower(u.model)||'-','-'||lower($3)||'-')>0)
             GROUP BY 1,2,3 ORDER BY 1,2,3 LIMIT 1024) rows",&[&since,&context,&model])?.get(0))
    }
}
