//! The adapter receives bounded evidence and returns data, never actions.
//! Rebuild every proposed input at commit to reject an intervening edit,
//! suppression, new note, project change or newly linked message.
use super::*;
use db::{AUTO_REPLY_LINK, SENT_MAIL};

mod originals;
mod routing;

// Older workers may request ordinary work. Strict data always requires an
// explicit capability for its particular activity, including before leasing.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Eligibility {
    allowed: Option<Vec<String>>,
    strict_allowed: Option<Vec<String>>,
    // Older workers pass "messages" straight to the provider. Never hand
    // them a source locator or internal metadata instead of a summary.
    #[serde(default)]
    original_sources: bool,
}

impl Eligibility {
    pub(super) fn allows(&self, activity: &str, strict: bool) -> bool {
        let includes = |list: &Vec<String>| list.iter().any(|name| name == activity);
        self.allowed.as_ref().is_none_or(includes)
            && (!strict || self.strict_allowed.as_ref().is_some_and(includes))
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct ThreadResult {
    thread: Uuid,
    context: String,
    digest: String,
    summary: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct TaskResult {
    key: String,
    digest: String,
    project: Option<String>,
    summary: Option<String>,
    priority: Option<i16>,
    deadline: Option<String>,
    scheduled: Option<String>,
    #[serde(default)]
    subtasks: Vec<String>,
    #[serde(default)]
    checklist: Vec<String>,
    relation: Option<String>,
    target: Option<String>,
    clarification: Option<String>,
    combined_summary: Option<String>,
}

fn backoff(tx: &mut Transaction, kind: &str, key: &str, digest: &str) -> Result<bool> {
    Ok(tx.query_opt("SELECT 1 FROM pilot.work_failures WHERE kind=$1 AND identity=$2 AND digest=$3 AND retry_at>now()",
        &[&kind,&key,&digest])?.is_some())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Target {
    pub(super) identity: String,
    pub(super) digest: Option<String>,
    pub(super) revision: Option<i64>,
}

// Atomically attach a durable receipt to the exact snapshot being submitted.
// An interruption leaves that receipt open and the input in bounded backoff.
pub(super) fn bind(
    tx: &mut Transaction,
    id: Uuid,
    activity: &str,
    t: &Target,
    policies: &[Policy],
    repeat: bool,
    strict: bool,
) -> Result<()> {
    let identity = &t.identity;
    let n=match activity {
        "reply_draft"=>{
            let draft=identity.parse::<Uuid>()?;
            tx.execute("UPDATE pilot.drafts d SET generation_attempt=$1
                FROM pilot.sources s, pilot.messages m, pilot.issues i
                WHERE d.id=$2 AND d.revision=$3 AND d.state='pending' AND d.lease_until>now()
                  AND d.source=s.message_id AND s.message_id=m.id AND NOT s.suppressed
                  AND m.issue_id=i.id AND m.message_note IS NOT NULL
                  AND ($5 OR NOT pilot.strict_contexts(m.contexts || ARRAY[i.context]))
                  AND (($4 AND d.generation_attempt=$1) OR (NOT $4 AND d.generation_attempt IS NULL))",
                &[&id,&draft,&t.revision,&repeat,&strict])?
        }
        "mail_summary" | "order_extract" | "mail_classify"=>{
            tx.execute("UPDATE pilot.sources s SET analysis_attempt=$1,
                    attempts=attempts+(NOT $6)::int, failure='unknown',
                    retry_at=CASE WHEN $6 THEN s.retry_at WHEN attempts>=2 THEN 'infinity'::timestamptz ELSE now()+interval '5 minutes' END
                FROM pilot.mail_work($4) w LEFT JOIN pilot.messages m ON m.id=w.message_id
                WHERE s.message_id=$2 AND s.message_id=w.message_id AND coalesce(m.revision,0)=$3
                    AND ($7 OR (s.routed AND NOT pilot.strict_contexts(m.contexts)))
                    AND $5=CASE WHEN NOT s.routed THEN 'mail_classify'
                         WHEN w.extract_order THEN 'order_extract' ELSE 'mail_summary' END
                    AND (($6 AND s.analysis_attempt=$1) OR (NOT $6 AND s.retry_at<=now()))",
                &[&id,&identity,&t.revision,&intake::order_processor(policies),&activity,&repeat,&strict])?
        }
        "thread_summary" | "task_update" | "project_assign"=>{
            let hash=t.digest.as_deref().context("Missing digest")?;
            let (kind,current)=if activity=="thread_summary"{
                let (thread,context)=identity.split_once('/').context("Thread key")?;
                ("thread",discussion(tx,thread.parse()?,context)?)
            } else {
                let key=tasks::number(identity)?;
                let row=tx.query_one("SELECT id FROM pilot.issues WHERE number=$1",&[&key])?;
                ("task",proposal(tx,row.get(0))?.map(|p| p.input))
            };
            let current=current.context("Withdrawn work")?;
            ensure!(strict || current["gdpr-strict"] == false, "Strict inference required");
            ensure!(current["digest"]==hash && (kind!="task" || task_activity(&current)==activity),"Changed work");
            if repeat {
                u64::from(tx.query_opt("SELECT 1 FROM pilot.work_failures WHERE kind=$1 AND identity=$2
                    AND digest=$3 AND attempt_id=$4",&[&kind,&identity,&hash,&id])?.is_some())
            } else {
                tx.execute("INSERT INTO pilot.work_failures AS f(kind,identity,digest,retry_at,attempt_id,attempts,failure)
                    VALUES ($1,$2,$3,now()+interval '5 minutes',$4,1,'unknown')
                    ON CONFLICT(kind,identity) DO UPDATE SET digest=$3,attempt_id=$4,failure='unknown',
                        attempts=CASE WHEN f.digest=$3 THEN f.attempts+1 ELSE 1 END,
                        retry_at=CASE WHEN f.digest=$3 AND f.attempts>=2 THEN 'infinity'::timestamptz ELSE excluded.retry_at END
                    WHERE f.digest<>$3 OR f.retry_at<=now()",&[&kind,&identity,&hash,&id])?
            }
        }
        _=>anyhow::bail!("Unknown activity"),
    };
    ensure!(n == 1, "Stale model input");
    Ok(())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Delay {
    kind: String,
    identity: String,
    digest: String,
    attempt: Option<Uuid>,
    reason: Option<String>,
    retry_seconds: Option<i32>,
    revision: Option<i64>,
}

pub(super) fn delay(client: &mut Client, request: Delay) -> Result<Value> {
    let Delay {
        kind,
        identity,
        digest,
        attempt,
        reason,
        retry_seconds,
        revision,
    } = request;
    let reason = reason.as_deref().unwrap_or("analysis");
    ensure!(
        matches!(
            reason,
            "analysis"
                | "not_dispatched"
                | "rejected"
                | "invalid_output"
                | "unknown"
                | "too_large"
                | "split"
        ),
        "Invalid retry"
    );
    let safe = matches!(reason, "not_dispatched" | "rejected" | "split");
    let seconds = retry_seconds.map(|s| s.clamp(1, 86400));
    if kind == "mail" {
        client.execute("UPDATE pilot.sources SET
            retry_at=CASE WHEN $3='too_large' OR (analysis_attempt IS NOT NULL AND NOT $4 AND attempts>=3)
                THEN 'infinity'::timestamptz
                ELSE now()+coalesce($5::integer,least(3600,60*(1<<least(attempts,6))))*interval '1 second' END,
            attempts=CASE WHEN analysis_attempt IS NULL THEN attempts+1 WHEN $4 THEN greatest(0,attempts-1) ELSE attempts END,
            failure=$3,analysis_attempt=NULL WHERE message_id=$1 AND NOT suppressed
            AND ($2::uuid IS NULL OR analysis_attempt=$2)
            AND ($6::bigint IS NULL OR $6=coalesce((SELECT revision FROM pilot.messages WHERE id=$1),0))",
            &[&identity,&attempt,&reason,&safe,&seconds,&revision])?;
    } else {
        ensure!(matches!(kind.as_str(), "task" | "thread"), "Unknown result");
        if let Some(attempt) = attempt {
            client.execute("UPDATE pilot.work_failures SET failure=$4,attempt_id=NULL,
                retry_at=CASE WHEN $4='too_large' OR (NOT $5 AND attempts>=3)
                    THEN 'infinity'::timestamptz ELSE now()+coalesce($6::integer,300)*interval '1 second' END,
                attempts=CASE WHEN $5 THEN greatest(0,attempts-1) ELSE attempts END
                WHERE kind=$1 AND identity=$2 AND digest=$3 AND attempt_id=$7",
                &[&kind,&identity,&digest,&reason,&safe,&seconds,&attempt])?;
        } else {
            client.execute("INSERT INTO pilot.work_failures(kind,identity,digest,retry_at,failure) VALUES($1,$2,$3,
                CASE WHEN $4='too_large' THEN 'infinity'::timestamptz ELSE now()+interval '5 minutes' END,$4)
                ON CONFLICT(kind,identity) DO UPDATE SET digest=excluded.digest,retry_at=excluded.retry_at,
                    failure=excluded.failure,attempt_id=NULL,attempts=0",
                &[&kind,&identity,&digest,&reason])?;
        }
    }
    Ok(json!(true))
}

fn task_activity(item: &Value) -> &'static str {
    if item["candidates"].is_array()
        || item["task_note"].is_string()
        || item["notes"]
            .as_array()
            .is_some_and(|notes| !notes.is_empty())
    {
        "task_update"
    } else {
        "project_assign"
    }
}

fn discussion(tx: &mut Transaction, thread: Uuid, context: &str) -> Result<Option<Value>> {
    // A reply may have arrived after the summarizer took its snapshot.
    // Until its own summary exists the old discussion digest is insufficient.
    let Some(policy) = tx.query_opt(
        "SELECT bool_or(pilot.strict_contexts(m.contexts))
         FROM pilot.messages m JOIN pilot.sources s ON s.message_id=m.id
         WHERE m.thread_id=$1 AND $2=ANY(m.contexts) AND NOT s.suppressed
         HAVING count(*)>=2 AND bool_and(s.summarized)",
        &[&thread, &context],
    )?
    else {
        return Ok(None);
    };
    // Archive copies deliberately have no model summary. They neither
    // supply evidence nor turn a single incoming message into a discussion.
    let rows=tx.query(&format!("SELECT m.id,m.headers->>'summary',m.headers->>'date',m.headers->>'from',m.headers->>'subject'
        FROM pilot.messages m JOIN pilot.sources s ON m.id=s.message_id
        LEFT JOIN ({SENT_MAIL}) sent ON sent.external_id=s.external_id AND sent.sender=s.sender
        WHERE m.thread_id=$1 AND $2=ANY(m.contexts) AND NOT s.suppressed AND s.summarized
        AND m.headers->>'summary'<>'' AND NOT ({AUTO_REPLY_LINK})
        AND s.local_key NOT LIKE 'imap:%' AND EXISTS (SELECT FROM pilot.contexts WHERE name=$2 AND NOT archived)
        ORDER BY sent_at DESC,m.id DESC LIMIT 24"),&[&thread,&context])?;
    if rows.len() < 2 {
        return Ok(None);
    }
    let evidence = rows
        .iter()
        .rev()
        .map(|r| {
            json!({"id":r.get::<_,String>(0),"summary":r.get::<_,String>(1),
        "date":r.get::<_,String>(2),"from":r.get::<_,String>(3),"subject":r.get::<_,String>(4)})
        })
        .collect::<Vec<_>>();
    let hash = digest(&evidence)?;
    Ok(Some(
        json!({"thread":thread,"context":context,"digest":hash,"messages":evidence,
            "gdpr-strict":policy.get::<_,bool>(0)}),
    ))
}

pub(super) fn next_threads(client: &mut Client, eligibility: &Eligibility) -> Result<Value> {
    if !eligibility.allows("thread_summary", false) {
        return Ok(json!([]));
    }
    let strict_allowed = eligibility.allows("thread_summary", true);
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    // Each deferred thread can displace at most one candidate. Keep a full
    // batch beyond those holds. Check the digest in Rust since a correction
    // can make new evidence eligible before the old retry time.
    let rows = tx.query(
        &format!(
            "WITH candidates AS (
            SELECT m.thread_id,c.name,max(m.sent_at) AS latest
            FROM pilot.messages m JOIN pilot.sources s ON m.id=s.message_id
            LEFT JOIN ({SENT_MAIL}) sent ON sent.external_id=s.external_id AND sent.sender=s.sender
            CROSS JOIN LATERAL unnest(m.contexts) c(name)
            LEFT JOIN pilot.thread_summaries t ON t.thread_id=m.thread_id AND t.context=c.name
            WHERE NOT s.suppressed AND t.digest IS NULL AND s.local_key NOT LIKE 'imap:%'
            AND NOT ({AUTO_REPLY_LINK})
            AND EXISTS(SELECT FROM pilot.contexts WHERE name=c.name AND NOT archived)
            GROUP BY m.thread_id,c.name
            HAVING count(*) FILTER (WHERE m.headers->>'summary'<>'')>=2 AND bool_and(s.summarized)
                AND ($1 OR NOT bool_or(pilot.strict_contexts(m.contexts)))
        )
        SELECT c.thread_id,c.name,f.digest,coalesce(f.retry_at>now(),false) AS delayed,
               coalesce(f.attempts>0 OR f.failure='split',false)
        FROM candidates c LEFT JOIN pilot.work_failures f
            ON f.kind='thread' AND f.identity=c.thread_id::text||'/'||c.name
        ORDER BY delayed,c.latest DESC,c.thread_id,c.name
        LIMIT (SELECT 6+count(*) FROM pilot.work_failures WHERE kind='thread' AND retry_at>now())"
        ),
        &[&strict_allowed],
    )?;
    let mut inputs = vec![];
    for row in rows {
        let thread: Uuid = row.get(0);
        let context: &str = row.get(1);
        let Some(item) = discussion(&mut tx, thread, context)? else {
            continue;
        };
        if !strict_allowed && item["gdpr-strict"] != false {
            continue;
        }
        let unchanged = row.get::<_, Option<&str>>(2) == item["digest"].as_str();
        let retry = unchanged && row.get::<_, bool>(4);
        if (unchanged && row.get::<_, bool>(3)) || (retry && !inputs.is_empty()) {
            continue;
        }
        inputs.push(item);
        if retry || inputs.len() == 6 {
            break;
        }
    }
    Ok(json!(inputs))
}
pub(super) fn threads(client: &mut Client, rows: Vec<ThreadResult>) -> Result<Value> {
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    let mut count = 0;
    for row in rows {
        let Some(current) = discussion(&mut tx, row.thread, &row.context)? else {
            continue;
        };
        if current["digest"] != row.digest {
            continue;
        }
        let summary = intake::clean_summary(&row.summary)?;
        tx.execute("INSERT INTO pilot.thread_summaries VALUES($1,$2,$3,$4)
            ON CONFLICT(thread_id,context) DO UPDATE SET digest=excluded.digest,summary=excluded.summary",
            &[&row.thread,&row.context,&row.digest,&summary])?;
        tx.execute(
            "UPDATE pilot.work_failures SET failure=NULL,attempt_id=NULL,attempts=0,retry_at=now()
            WHERE kind='thread' AND identity=$1 AND digest=$2",
            &[&format!("{}/{}", row.thread, row.context), &row.digest],
        )?;
        count += 1;
    }
    tx.commit()?;
    Ok(json!(count))
}

struct Proposal {
    input: Value,
    // Preserve the project fingerprint format without exposing these
    // summaries to a task update, even on the worker socket.
    project_summaries: Vec<String>,
}

fn proposal(tx: &mut Transaction, id: Uuid) -> Result<Option<Proposal>> {
    let zone = super::super::agenda::timezone();
    // Only instructions saved under the new policy can opt a previously
    // local-only task into processing. Old primary notes keep their original
    // manual/daily cutoff. A batch fits one annotated source per instruction.
    let Some(row) = tx.query_opt(
        &format!(
            "SELECT i.number,i.context,i.title,i.summary,i.revision,i.priority,i.deadline::text,
        i.scheduled,i.project,i.project_manual,i.project_checked,
        (i.note_changed AT TIME ZONE $2::text)::date::text AS note_day,
        CASE WHEN i.note_pending AND (i.note_origin IS NOT NULL OR
            (NOT x.external AND i.note_changed<=c.requested_at)) THEN i.note END AS task_note,
        ARRAY(SELECT name FROM pilot.projects WHERE context=i.context ORDER BY name) AS projects,
        coalesce((SELECT jsonb_agg(jsonb_build_object('id',n.id,'note',n.note,
            'immediate',n.immediate,'has_source',n.message_id IS NOT NULL,
            'written_on',(n.created_at AT TIME ZONE $2::text)::date)
            ORDER BY n.created_at,n.id) FROM (
                SELECT n.* FROM pilot.instructions n
                WHERE n.issue_id=i.id AND n.consumed_at IS NULL
                    AND (n.immediate OR (NOT x.external AND n.created_at<=c.requested_at))
                    AND (n.message_id IS NULL OR EXISTS(
                        SELECT FROM pilot.readable_messages m
                        WHERE m.id=n.message_id AND m.issue_id=i.id AND i.context=ANY(m.contexts)
                            AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')))
                ORDER BY n.created_at,n.id LIMIT CASE WHEN i.route_message IS NULL THEN 8 ELSE 7 END
            ) n),'[]') AS notes,
        ARRAY(SELECT m.headers->>'summary' FROM pilot.messages m
            LEFT JOIN pilot.sources s ON s.message_id=m.id
            LEFT JOIN ({SENT_MAIL}) sent ON sent.external_id=s.external_id AND sent.sender=s.sender
            WHERE m.issue_id=i.id AND NOT ({AUTO_REPLY_LINK})
            AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
            ORDER BY m.sent_at DESC,m.id LIMIT 8) AS summaries,
        i.manual_fields,
        c.gdpr_strict OR EXISTS (
            SELECT FROM pilot.messages m WHERE m.issue_id=i.id
            AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
            AND pilot.strict_contexts(m.contexts)
        ) AS strict, x.external, i.note_origin, i.route_message,
        coalesce(i.summary_from_mail, EXISTS (
            SELECT FROM pilot.messages m WHERE m.issue_id=i.id AND m.headers->>'summary'=i.summary
        )) AS from_mail
        FROM pilot.issues i JOIN pilot.contexts c ON c.name=i.context
        CROSS JOIN LATERAL (SELECT i.external_origin OR EXISTS (
            SELECT FROM pilot.messages m WHERE m.issue_id=i.id
            AND (m.id LIKE 'slack:%' OR m.id LIKE 'imap:%')) AS external) x
        WHERE i.id=$1 AND NOT i.completed AND NOT c.archived"
        ),
        &[&id, &zone],
    )?
    else {
        return Ok(None);
    };
    let title: &str = row.get("title");
    let summary: &str = row.get("summary");
    let project: Option<&str> = row.get("project");
    let note: Option<&str> = row.get("task_note");
    let names: Vec<String> = row.get("projects");
    let mut notes: Value = row.get("notes");
    let messages: Vec<String> = row.get("summaries");
    let checked = digest(&(title, summary, &names, &messages))?;
    let route: Option<&str> = row.get("route_message");
    let update = route.is_some() || note.is_some() || !notes.as_array().unwrap().is_empty();
    let assign = project.is_none()
        && !row.get::<_, bool>("project_manual")
        && !names.is_empty()
        && (update
            || (!row.get::<_, bool>("external")
                && row.get::<_, Option<&str>>("project_checked") != Some(&checked)));
    if !assign && !update {
        return Ok(None);
    }
    let context: &str = row.get("context");
    let mut item = json!({"key":format!("PILOT-{}",row.get::<_,i64>("number")),"context":context,
        "title":title,"summary":summary,"revision":row.get::<_,i64>("revision"),
        "priority":row.get::<_,i16>("priority"),"deadline":row.get::<_,Option<String>>("deadline"),"scheduled":row.get::<_,Option<String>>("scheduled"),
        "manual":row.get::<_,Vec<String>>("manual_fields"),"project":project,"choices":if assign{names}else{vec![]},
        "task_note":note,"checked":checked});
    if update {
        let operator_note =
            note.filter(|_| row.get::<_, Option<&str>>("note_origin") == Some("reader"));
        let instructions = operator_note
            .into_iter()
            .chain(
                notes
                    .as_array()
                    .unwrap()
                    .iter()
                    .filter(|n| n["immediate"] == true)
                    .filter_map(|n| n["note"].as_str()),
            )
            .collect::<Vec<_>>();
        let (children, items) = tasks::step_permissions(&instructions);
        item["allow_subtasks"] = json!(children);
        item["allow_checklist"] = json!(items);
        let mut dates = notes
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|n| db::note_deadline(n["note"].as_str()?, n["written_on"].as_str()?))
            .collect::<Vec<_>>();
        if let (Some(note), Some(day)) = (note, row.get::<_, Option<&str>>("note_day")) {
            dates.extend(db::note_deadline(note, day));
        }
        item["allow_deadline_clear"] = json!(dates.iter().any(|d| d == "clear"));
        dates.retain(|d| d != "clear");
        if !dates.is_empty() {
            item["deadline_dates"] = json!(dates);
        }
        if children || items {
            let (existing_subtasks, existing_checklist) = tasks::existing_steps(tx, id)?;
            item["existing_subtasks"] = json!(existing_subtasks);
            item["existing_checklist"] = json!(existing_checklist);
        }
        if row.get::<_, bool>("from_mail") {
            item["summary"] = Value::Null;
        }
        let sources = originals::messages(tx, id, context, &notes, route)?;
        if route.is_some() {
            if sources.is_empty() {
                return Ok(None);
            }
            item["candidates"] = routing::candidates(tx, id, row.get("strict"))?;
        }
        for (index, note) in notes.as_array_mut().unwrap().iter_mut().enumerate() {
            let fields = note.as_object_mut().unwrap();
            fields.remove("immediate");
            // Do not consume a message note on the strength of other mail
            // when its own original is unavailable or no longer permitted.
            if fields.remove("has_source") == Some(Value::Bool(true))
                && !sources.iter().any(|source| source["notes"][0] == index)
            {
                return Ok(None);
            }
        }
        item["messages"] = Value::Array(sources);
    } else {
        item["messages"] = json!(messages);
    }
    item["notes"] = notes;
    item["gdpr-strict"] = json!(row.get::<_, bool>("strict"));
    item["digest"] = json!(digest(&item)?);
    Ok(Some(Proposal {
        input: item,
        project_summaries: messages,
    }))
}

pub(super) fn next_tasks(client: &mut Client, eligibility: &Eligibility) -> Result<Value> {
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    let mut pending = std::collections::BTreeSet::new();
    let mut work = vec![];
    let quick = eligibility
        .allowed
        .as_deref()
        .is_some_and(|a| a == ["task_update"]);
    let candidates = tx.query("SELECT id FROM pilot.issues i JOIN pilot.contexts c ON c.name=i.context
        WHERE NOT c.archived AND NOT i.completed AND (
            i.route_message IS NOT NULL OR (i.note_pending AND i.note_origin IS NOT NULL) OR EXISTS (
                SELECT FROM pilot.instructions n WHERE n.issue_id=i.id AND n.immediate AND n.consumed_at IS NULL
            ) OR (NOT i.external_origin AND (c.requested_at IS NOT NULL OR
                (NOT $1 AND i.project IS NULL AND NOT i.project_manual
                 AND EXISTS(SELECT FROM pilot.projects WHERE context=i.context)))))
        ORDER BY c.requested_at NULLS LAST,i.number", &[&quick])?;
    for row in candidates {
        if let Some(Proposal { input: item, .. }) = proposal(&mut tx, row.get(0))? {
            pending.insert(item["context"].as_str().unwrap().to_owned());
            let activity = task_activity(&item);
            if work.len() < 4
                && (activity != "task_update" || eligibility.original_sources)
                && eligibility.allows(activity, item["gdpr-strict"] != false)
                && !backoff(
                    &mut tx,
                    "task",
                    item["key"].as_str().unwrap(),
                    item["digest"].as_str().unwrap(),
                )?
            {
                work.push(item);
            }
        }
    }
    let names = pending.into_iter().collect::<Vec<_>>();
    if tx
        .query_opt(
            "SELECT 1 FROM pilot.contexts
             WHERE requested_at IS NOT NULL AND NOT name=ANY($1) LIMIT 1",
            &[&names],
        )?
        .is_some()
    {
        tx.execute(
            "UPDATE pilot.contexts SET requested_at=NULL,processed_at=now()
            WHERE requested_at IS NOT NULL AND NOT name=ANY($1)",
            &[&names],
        )?;
    }
    tx.commit()?;
    Ok(json!(work))
}

pub(super) fn task(client: &mut Client, result: TaskResult) -> Result<Value> {
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    // Serialize model-created children, merges and task completions.
    tasks::hierarchy::lock(&mut tx)?;
    let Some(row) = tx.query_opt(
        "SELECT id FROM pilot.issues WHERE number=$1 FOR UPDATE",
        &[&tasks::number(&result.key)?],
    )?
    else {
        return Ok(json!(false));
    };
    let id: Uuid = row.get(0);
    let Some(Proposal {
        input,
        project_summaries,
    }) = proposal(&mut tx, id)?
    else {
        return Ok(json!(false));
    };
    if input["digest"] != result.digest {
        return Ok(json!(false));
    }
    let choices = input["choices"].as_array().unwrap();
    if let Some(name) = &result.project {
        ensure!(
            choices.iter().any(|v| v == name),
            "Choose an existing project"
        );
    }
    let note_ids = input["notes"]
        .as_array()
        .unwrap()
        .iter()
        .map(|n| n["id"].as_str().unwrap().parse::<Uuid>())
        .collect::<Result<Vec<_>, _>>()?;
    let task_note = input["task_note"].is_string();
    let count = (note_ids.len() + usize::from(task_note)) as i32;
    let summary = if count > 0 || input["candidates"].is_array() {
        Some(intake::clean_summary(
            result.summary.as_deref().context("Note result required")?,
        )?)
    } else {
        ensure!(
            result.summary.is_none()
                && result.priority.is_none()
                && result.deadline.is_none()
                && result.scheduled.is_none(),
            "Project assignment cannot edit task fields"
        );
        None
    };
    ensure!(
        result.priority.is_none_or(|p| (1..=4).contains(&p)),
        "Invalid priority"
    );
    let instructions = input["task_note"]
        .as_str()
        .into_iter()
        .chain(
            input["notes"]
                .as_array()
                .unwrap()
                .iter()
                .filter_map(|n| n["note"].as_str()),
        )
        .collect::<Vec<_>>();
    let matching = result.relation.as_deref() == Some("same");
    if input["candidates"].is_array() {
        routing::check_priority(result.priority, &instructions)?;
    }
    let clear_deadline = result.deadline.as_deref() == Some("clear");
    ensure!(
        !clear_deadline || input["allow_deadline_clear"] == true,
        "Unrequested deadline removal"
    );
    let deadline = result.deadline.as_ref().filter(|_| !clear_deadline);
    for (field, day) in [
        ("deadline", deadline),
        ("scheduled", result.scheduled.as_ref()),
    ] {
        let Some(day) = day else { continue };
        ensure!(tasks::date(day)?.is_some(), "Invalid proposed task date");
        ensure!(
            input["manual"]
                .as_array()
                .unwrap()
                .iter()
                .any(|k| k == field)
                || (!matching && input[field] == *day)
                || instructions.iter().any(|note| note.contains(day))
                || (field == "deadline"
                    && input["deadline_dates"]
                        .as_array()
                        .is_some_and(|dates| dates.iter().any(|date| date == day))),
            "A new date must appear in an operator note"
        );
    }
    let permissions = (
        input["allow_subtasks"] == true,
        input["allow_checklist"] == true,
    );
    let explicit_priority = result.priority.is_some()
        && routing::check_priority(result.priority, &instructions).is_ok();
    let explicit_schedule = result.scheduled.as_deref().is_some_and(|date| {
        let cue=regex::Regex::new(r"(?i)\b(?:schedule(?:d)?|plan(?:ned)?|einplanen|geplant|termin)\s*(?:for|on|am|für|auf)?\s*[:=]?\s*(\d{4}-\d{2}-\d{2})\b").unwrap();
        let mut days=instructions.iter().flat_map(|note|cue.captures_iter(note));
        days.next().is_some_and(|m| &m[1]==date) && days.all(|m|&m[1]==date)
    });
    let outcome = routing::decide(&mut tx, id, &input, &result)?;
    let (id, summary, merged) = match &outcome {
        routing::Outcome::Combined(target, text) => (*target, Some(text.to_owned()), true),
        _ => (id, summary, false),
    };
    // At Apply a dated instruction has already been resolved against the
    // operator's local day. Carry it across a merge even if the model
    // omitted a date it thought was unchanged. Never copy the default.
    let deadline = if merged && result.deadline.is_none() && input["allow_deadline_clear"] != true {
        input["deadline_dates"]
            .as_array()
            .and_then(|dates| match dates.as_slice() {
                [day] => day.as_str(),
                _ => None,
            })
    } else {
        deadline.map(String::as_str)
    };
    let clear_deadline = clear_deadline
        || (merged
            && result.deadline.is_none()
            && input["allow_deadline_clear"] == true
            && input["deadline_dates"].is_null());
    // A deterministic user directive is a manual edit even when a model
    // relays it or repeats the deadline already applied during triage.
    let explicit_deadline = clear_deadline
        || input["deadline_dates"].as_array().is_some_and(|dates| {
            let chosen =
                deadline.or_else(|| (!merged).then(|| input["deadline"].as_str()).flatten());
            chosen.is_some_and(|day| !dates.is_empty() && dates.iter().all(|d| d == day))
        });
    let mut directed = Vec::new();
    if explicit_priority {
        directed.push("priority");
    }
    if explicit_schedule {
        directed.push("scheduled");
    }
    if explicit_deadline {
        directed.push("deadline");
    }
    // A task update already considered all project choices. If none fit,
    // record that decision against the revised task to avoid a second call.
    let checked = match summary.as_deref() {
        Some(text) if !choices.is_empty() && result.project.is_none() => {
            digest(&(&input["title"], text, choices, project_summaries))?
        }
        _ => input["checked"].as_str().unwrap().to_owned(),
    };
    tx.execute("UPDATE pilot.issues SET project=CASE WHEN $10 THEN project ELSE coalesce($2,project) END,
        project_checked=CASE WHEN $10 THEN NULL ELSE $3 END,
        summary=coalesce($4,summary),note_pending=note_pending AND NOT $5,
        summary_from_mail=CASE WHEN $4::text IS NULL THEN summary_from_mail ELSE false END,
        external_origin=external_origin OR EXISTS(SELECT FROM pilot.messages m WHERE m.issue_id=$1
            AND (m.id LIKE 'imap:%' OR m.id LIKE 'slack:%')),
        priority=CASE WHEN 'priority'=ANY(manual_fields)
                      OR ('priority'=ANY(instruction_fields) AND NOT 'priority'=ANY($11::text[]))
                      THEN priority ELSE coalesce($6,priority) END,
        deadline=CASE WHEN 'deadline'=ANY(manual_fields)
                      OR ('deadline'=ANY(instruction_fields) AND NOT 'deadline'=ANY($11::text[]))
                      THEN deadline
                      WHEN $9 THEN NULL ELSE coalesce($7::text::date,deadline) END,
        scheduled=CASE WHEN 'scheduled'=ANY(manual_fields)
                       OR ('scheduled'=ANY(instruction_fields) AND NOT 'scheduled'=ANY($11::text[]))
                       THEN scheduled ELSE coalesce($8,scheduled) END,
        instruction_fields=instruction_fields || ARRAY(SELECT f FROM unnest($11::text[]) f WHERE NOT f=ANY(instruction_fields)),
        route_message=NULL
        WHERE id=$1",&[&id,&result.project,&checked,&summary,&task_note,
            &result.priority,&deadline,&result.scheduled,&clear_deadline,&merged,&directed])?;
    tasks::add_steps(
        &mut tx,
        id,
        permissions,
        &result.subtasks,
        &result.checklist,
    )?;
    if let routing::Outcome::Review(review) = outcome {
        tasks::routing::save_review(&mut tx, id, review)?;
    }
    if count > 0 {
        let applied = tx.execute(
            "UPDATE pilot.instructions SET consumed_at=now() WHERE id=ANY($1)
            AND issue_id=$2 AND consumed_at IS NULL",
            &[&note_ids, &id],
        )?;
        ensure!(applied == note_ids.len() as u64, "Notes changed");
        tx.execute(
            "UPDATE pilot.contexts SET processed_notes=processed_notes+$2 WHERE name=$1",
            &[&input["context"].as_str(), &count],
        )?;
    }
    tx.execute(
        "UPDATE pilot.work_failures SET failure=NULL,attempt_id=NULL,attempts=0,retry_at=now()
        WHERE kind='task' AND identity=$1 AND digest=$2",
        &[&result.key, &result.digest],
    )?;
    tx.commit()?;
    Ok(json!(true))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strict_work_requires_explicit_activity_eligibility() {
        let parse = |value| match serde_json::from_value::<Adapter>(value).unwrap() {
            Adapter::NextMail(e)
            | Adapter::NextDraft(e)
            | Adapter::NextTasks(e)
            | Adapter::NextThreads(e) => e,
            _ => panic!("Expected work request"),
        };
        for (op, activity) in [
            ("next_mail", "mail_summary"),
            ("next_draft", "reply_draft"),
            ("next_threads", "thread_summary"),
            ("next_tasks", "project_assign"),
        ] {
            let ordinary = parse(json!({"op":op}));
            assert!(ordinary.allows(activity, false));
            assert!(!ordinary.allows(activity, true));
            let restricted = parse(json!({"op":op,"strict_allowed":[activity]}));
            assert!(restricted.allows(activity, true));
            assert!(!restricted.allows("mail_classify", true));
            let blocked = parse(json!({"op":op,"allowed":[],"strict_allowed":[activity]}));
            assert!(!blocked.allows(activity, false));
            assert!(!blocked.allows(activity, true));
        }
    }
}
