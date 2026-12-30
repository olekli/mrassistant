//! Reader access is mediated by the HTTPS gateway. Only the local adapter
//! can submit mailbox and model evidence.
use super::{Incoming, Page, Status, db, orders, policy::Policy, read_frame, send, tasks};
use anyhow::{Context, Result, ensure};
use postgres::{Client, GenericClient, Transaction};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::fs;
use std::os::unix::fs::FileTypeExt;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::PathBuf;
use std::time::Duration;
use uuid::Uuid;

mod accounts;
pub(super) mod attachments;
pub(super) mod backfill;
mod calendar;
pub(super) mod drafts;
mod fetchmail;
pub(super) mod finance;
mod intake;
mod jobs;
pub(super) mod reader;
mod register;
pub(super) mod sandbox;
pub(super) mod settings;
pub(super) mod similarity;
pub(super) mod slack;
pub(super) mod usage;
mod usage_limits;

#[derive(Clone)]
pub(super) struct Live {
    pub dir: PathBuf,
    pub sender_dir: Option<PathBuf>,
    pub downloads: attachments::Downloads,
    pub mail_sync: std::sync::Arc<std::sync::Mutex<Option<crate::poll::MailSync>>>,
    pub fetchmail: fetchmail::Monitor,
}

pub(super) fn configure(client: &mut Client, policies: &[Policy], live: bool) -> Result<()> {
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    let installed = tx.query_opt("SELECT 1 FROM pilot.live", &[])?.is_some();
    ensure!(live || !installed, "This installation requires live mode");
    if live {
        intake::check_options(&mut tx)?;
    }
    if live && !installed {
        ensure!(
            tx.query_opt(
                "SELECT 1 FROM pilot.messages UNION ALL SELECT 1 FROM pilot.issues
            UNION ALL SELECT 1 FROM pilot.provider UNION ALL SELECT 1 FROM pilot.appointments
            UNION ALL SELECT 1 FROM pilot.commands LIMIT 1",
                &[]
            )?
            .is_none(),
            "Use a fresh dedicated database for live mail"
        );
        tx.execute("DELETE FROM pilot.calendars", &[])?;
        tx.execute("DELETE FROM pilot.projects", &[])?;
        tx.execute("DELETE FROM pilot.contexts", &[])?;
        tx.execute("INSERT INTO pilot.live DEFAULT VALUES", &[])?;
    }
    let names: Vec<_> = policies.iter().map(|p| p.name.as_str()).collect();
    ensure!(
        tx.query_opt(
            "SELECT 1 FROM pilot.contexts WHERE NOT managed AND NOT (name=ANY($1))
             AND NOT (name='briefing' AND archived) LIMIT 1",
            &[&names]
        )?
        .is_none(),
        "Existing contexts missing from policy. Refusing to orphan work"
    );
    let strict: Vec<_> = policies
        .iter()
        .filter(|p| p.gdpr_strict)
        .map(|p| p.name.as_str())
        .collect();
    let changed = tx
        .query_opt(
            "SELECT 1 FROM pilot.contexts WHERE gdpr_strict <> (name=ANY($1)) LIMIT 1",
            &[&strict],
        )?
        .is_some();
    for p in policies {
        let ledger = if p.processor == super::policy::Processor::Orders {
            Some("orders")
        } else {
            p.ledger.as_deref()
        };
        tx.execute("INSERT INTO pilot.contexts(name,update_at,gdpr_strict,triage_enabled,ledger) VALUES($1,$2::text::time,$3,$4,$5)
            ON CONFLICT(name) DO UPDATE SET update_at=excluded.update_at,gdpr_strict=excluded.gdpr_strict,triage_enabled=excluded.triage_enabled,ledger=excluded.ledger
            WHERE (pilot.contexts.update_at,pilot.contexts.gdpr_strict,pilot.contexts.triage_enabled,pilot.contexts.ledger) IS DISTINCT FROM (excluded.update_at,excluded.gdpr_strict,excluded.triage_enabled,excluded.ledger)",
            &[&p.name,&p.update_at,&p.gdpr_strict,&p.triage,&ledger])?;
    }
    if changed {
        // Re-run the same membership checks for existing mixed routes. Set
        // issue_id explicitly to fire draft invalidation on a detached task.
        tx.execute(
            "UPDATE pilot.threads SET contexts=contexts
            WHERE (contexts && $1 AND NOT contexts <@ $1)
               OR (cardinality(excluded_contexts)>0 AND NOT contexts && $1)",
            &[&strict],
        )?;
        tx.execute("WITH affected AS (
            UPDATE pilot.messages SET contexts=contexts,issue_id=issue_id,revision=revision+1
            WHERE (contexts && $1 AND NOT contexts <@ $1)
               OR (cardinality(excluded_contexts)>0 AND NOT contexts && $1)
            RETURNING id,issue_id,thread_id
        ), notes AS (
            UPDATE pilot.instructions n SET issue_id=a.issue_id FROM affected a
            WHERE n.message_id=a.id AND n.consumed_at IS NULL AND n.issue_id IS DISTINCT FROM a.issue_id
        ), flags AS (
            DELETE FROM pilot.flag_queue q USING affected a WHERE q.message_id=a.id
        )
        DELETE FROM pilot.thread_summaries WHERE thread_id IN (SELECT thread_id FROM affected)", &[&strict])?;
        orders::cleanup(&mut tx)?;
    }
    if live {
        settings::seed_if_complete(&mut tx, policies)?;
        // Earlier versions retried all unverified requests, including mail
        // that cannot be identified safely. Keep the local Seen decisions.
        intake::block_ambiguous_flags(&mut tx)?;
    }
    if live && finance::enabled(policies) {
        settings::ensure_finance(&mut tx, policies)?;
        finance::backfill(&mut tx)?;
    }
    // A previous worker heartbeat cannot enable a replacement installation.
    tx.execute(
        "UPDATE pilot.live SET similarity_checked=NULL WHERE similarity_checked IS NOT NULL",
        &[],
    )?;
    similarity::cleanup(&mut tx)?;
    tx.commit()?;
    Ok(())
}

pub(super) fn generation(tx: &mut impl GenericClient) -> Result<i64> {
    Ok(tx
        .query_one("SELECT generation FROM pilot.changes", &[])?
        .get(0))
}

pub(super) fn health(
    tx: &mut impl GenericClient,
    status: &mut Status,
    policies: &[Policy],
) -> Result<()> {
    let process_orders = intake::order_processor(policies);
    let value:Value=tx.query_one("SELECT jsonb_build_object(
        'settings',context_settings IS NOT NULL,'slack_ready',slack_catalog IS NOT NULL,'worker_checked',worker_checked,'mail_checked',mail_checked,'flags_checked',flags_checked,
        'calendar_checked',calendar_checked,'calendar_pending',calendar_requested IS NOT NULL,'imported_at',imported_at,'problems',problems,
        'classify_from',classify_from,
        'similarity',jsonb_build_object(
            'enabled',coalesce(similarity_checked>now()-interval '90 seconds',false),
            'trial',true,'threshold',$2::real,
            'examples',(SELECT count(*) FROM pilot.sources WHERE similar_example),
            'matched',(SELECT count(*) FROM pilot.sources WHERE NOT similar_example AND similarity_score >= $2),
            'failed',(SELECT count(*) FROM pilot.sources WHERE embedding_retry='infinity')),
        'inference',jsonb_build_object('mode',inference_mode,'checked',inference_checked,
            'policy_revision',inference_revision,'blocked',inference_blocked,
            'stale',coalesce(inference_mode='broker' AND inference_checked<now()-interval '1 minute',false),
            'in_flight',(SELECT count(*) FROM pilot.model_calls WHERE finished_at IS NULL AND started_at>=now()-interval '5 minutes'),
            'last_success',(SELECT max(finished_at) FROM pilot.model_calls WHERE ok),
            'last_by_activity',(SELECT jsonb_object_agg(activity,t) FROM (
                SELECT activity,max(finished_at) t FROM pilot.model_calls WHERE ok GROUP BY activity) times),
            'oldest_pending',(SELECT min(s.indexed_at) FROM pilot.mail_work($1) w JOIN pilot.sources s USING(message_id)),
            'oldest_draft',(SELECT min(created_at) FROM pilot.drafts WHERE state='pending'),
            'held_mail',(SELECT count(*) FROM pilot.sources WHERE retry_at='infinity' AND NOT suppressed),
            'held_work',(SELECT count(*) FROM pilot.work_failures WHERE retry_at='infinity'),
            'incomplete',(SELECT count(*) FROM pilot.model_calls WHERE finished_at IS NULL AND started_at<now()-interval '5 minutes')),
        'offline',worker_checked IS NULL OR worker_checked<now()-interval '5 minutes',
        'captured',(SELECT count(*) FROM pilot.sources),
        'messages',(SELECT count(*) FROM pilot.messages),
        'pending_analysis',(SELECT count(*) FROM pilot.mail_work($1)),
        'summarized',(SELECT count(*) FROM pilot.sources WHERE summarized AND NOT suppressed),
        'order_analyses',(SELECT count(*) FROM pilot.sources WHERE extracted AND NOT suppressed),
        'threads',(SELECT count(*) FROM pilot.thread_summaries),
        'appointments',(SELECT count(*) FROM pilot.appointments),
        'calendars',(SELECT count(*) FROM pilot.calendars),
        'unrouted',(SELECT count(*) FROM pilot.sources WHERE NOT routed AND NOT suppressed),
        'held',(SELECT count(*) FROM pilot.sources s LEFT JOIN pilot.model_calls c ON s.analysis_attempt=c.id
                   WHERE s.failure IS NOT NULL AND NOT s.suppressed
                    AND (c.id IS NULL OR c.finished_at IS NOT NULL OR c.started_at<now()-interval '5 minutes')),
        'replies',(SELECT jsonb_object_agg(state,n) FROM
            (SELECT state,count(*) n FROM pilot.drafts WHERE state!='discarded' GROUP BY state) d),
        'sender_online',coalesce(sender_checked>now()-interval '45 seconds',false),
        'pending_flags',(SELECT count(*) FROM pilot.flag_queue WHERE failure IS NULL OR failure='verification'),
        'failed_flags',(SELECT count(*) FROM pilot.flag_queue WHERE failure='verification'),
        'blocked_flags',(SELECT count(*) FROM pilot.flag_queue WHERE failure IN ('duplicate','missing')),
        'register',(SELECT jsonb_object_agg(kind,n) FROM (SELECT kind,count(*) n FROM pilot.register GROUP BY kind) rows),
        'contexts',(SELECT jsonb_object_agg(name,jsonb_build_object('gdpr-strict',gdpr_strict,'update_at',update_at,'pending',requested_at IS NOT NULL,
            'updated',processed_at,'notes',processed_notes)) FROM pilot.contexts WHERE NOT archived)
        ) FROM pilot.live",&[&process_orders, &similarity::THRESHOLD])?.get(0);
    if value["offline"] == true {
        status.problem = Some("Mailbox worker offline".into());
    } else if let Some(problems) = value["problems"].as_object().filter(|o| !o.is_empty()) {
        status.problem = Some(format!(
            "Delayed · {}",
            problems.keys().cloned().collect::<Vec<_>>().join(", ")
        ));
    }
    if status.problem.is_none() && value["inference"]["stale"] == true {
        status.problem = Some("Broker capability check overdue".into());
    }
    if status.problem.is_none()
        && value["inference"]["blocked"]
            .as_object()
            .is_some_and(|o| !o.is_empty())
    {
        status.problem = Some("Model activities paused. Check status for details".into());
    }
    let mut value = value;
    if let Some(tasks) = super::todoist::summary(tx)? {
        status.configured = true;
        status.automatic = tasks["enabled"] == true;
        status.last_sync = tasks["last_pull"].as_str().map(str::to_owned);
        status.pending = tasks["pending"].as_i64().unwrap_or_default();
        status.oldest_pending = tasks["oldest_pending"].as_str().map(str::to_owned);
        status.held = tasks["held"].as_i64().unwrap_or_default();
        status.retry_after = tasks["paused_until"].as_str().map(str::to_owned);
        value["todoist"] = tasks;
    }
    status.live = Some(value);
    Ok(())
}

// Only the explicit sync view needs message metadata. Keep it out of the
// regular status response, which also serves as a deployment health check.
pub(super) fn flag_details(tx: &mut impl GenericClient) -> Result<Value> {
    let rows = tx.query(
        "SELECT jsonb_build_object(
            'reason', q.failure, 'subject', left(coalesce(m.headers->>'subject',''),256),
            'date', left(coalesce(m.headers->>'date',''),96), 'contexts', m.contexts[1:16],
            'seen', q.seen, 'attempts', q.attempts, 'uid', s.uid,
            'retry_at', CASE WHEN q.failure='verification' THEN q.retry_at END)
        FROM pilot.flag_queue q JOIN pilot.sources s ON s.message_id=q.message_id
        JOIN pilot.messages m ON m.id=q.message_id
        WHERE q.failure IN ('verification','duplicate','missing')
          AND s.uid IS NOT NULL AND NOT s.suppressed
          AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
        ORDER BY CASE WHEN q.failure='verification' THEN q.retry_at END NULLS LAST,
                 s.uid LIMIT 50",
        &[],
    )?;
    Ok(Value::Array(
        rows.into_iter().map(|row| row.get(0)).collect(),
    ))
}

fn digest(data: &impl serde::Serialize) -> Result<String> {
    Ok(format!("{:x}", Sha256::digest(serde_json::to_vec(data)?)))
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Adapter {
    Config,
    SeedSettings {
        descriptions: std::collections::BTreeMap<String, String>,
    },
    SourceSettings,
    SlackCatalog {
        workspace_id: String,
        workspace: String,
        conversations: Vec<Value>,
    },
    SlackThread(slack::Thread),
    AccountMail(accounts::Mail),
    AccountCalendar(accounts::Calendar),
    SimilarityNext {
        model: String,
        preparation: String,
    },
    SimilarityFinish(similarity::Finish),
    Feeds,
    Inventory {
        max_uid: i64,
        validity: i64,
        classify_from: String,
        binding: Option<String>,
    },
    Capture {
        rows: Vec<intake::Capture>,
    },
    Imported,
    NextMail(jobs::Eligibility),
    NextBackfill {
        limit: u32,
    },
    BackfillResults {
        rows: Vec<backfill::Decision>,
    },
    Analysis {
        rows: Vec<intake::Analysis>,
    },
    NextThreads(jobs::Eligibility),
    Threads {
        rows: Vec<jobs::ThreadResult>,
    },
    NextTasks(jobs::Eligibility),
    UsageStart(usage::Start),
    UsageFinish(usage::Finish),
    InferenceStatus {
        mode: String,
        revision: Option<String>,
        blocked: std::collections::BTreeMap<String, String>,
    },
    InferenceState,
    InferenceAllowance,
    NextDraft(jobs::Eligibility),
    DraftResult {
        id: Uuid,
        revision: i64,
        result: Option<drafts::Generated>,
        retry_seconds: Option<i32>,
    },
    Task {
        result: jobs::TaskResult,
    },
    Delay(jobs::Delay),
    Flags,
    Seen {
        rows: Vec<intake::Seen>,
    },
    FlagResult {
        id: String,
        revision: i64,
        verified: bool,
        exception: Option<intake::FlagException>,
    },
    Register {
        rows: Vec<register::Entry>,
    },
    Calendar {
        context: String,
        name: String,
        events: Option<Vec<calendar::Appointment>>,
    },
    Check {
        component: String,
        ok: bool,
    },
    MailSync {
        report: crate::poll::MailSync,
    },
    Fetchmail {
        report: Option<fetchmail::Report>,
    },
}

impl Live {
    // The durable report belongs to the IMAP process. Cache its last sample
    // here so viewing a page never waits on the adapter or on the IMAP lock.
    pub fn sync_status(&self, status: &mut Status) {
        if let Some(value) = &mut status.live {
            if let Some(report) = *self.mail_sync.lock().unwrap() {
                value["mail_sync"] = json!(report);
            }
            self.fetchmail.describe(value);
        }
    }

    pub fn start(&self, pool: db::Pool, policies: Vec<Policy>) -> Result<()> {
        if let Some(dir) = &self.sender_dir {
            ensure!(
                dir.canonicalize()? != self.dir.canonicalize()?,
                "Use a separate sender directory"
            );
            Self::listen(dir.join("sender.sock"), pool.clone(), drafts::submission)?;
        }
        let live = self.clone();
        Self::listen(self.dir.join("worker.sock"), pool, move |client, op| {
            live.dispatch(client, &policies, op)
        })
    }

    fn listen<T: serde::de::DeserializeOwned>(
        path: PathBuf,
        pool: db::Pool,
        dispatch: impl Fn(&mut Client, T) -> Result<Value> + Send + 'static,
    ) -> Result<()> {
        if let Ok(meta) = path.symlink_metadata() {
            ensure!(meta.file_type().is_socket(), "Unexpected adapter path");
            fs::remove_file(&path)?;
        }
        let listener = UnixListener::bind(path)?;
        std::thread::spawn(move || {
            for stream in listener.incoming().flatten() {
                if Self::handle(&pool, &dispatch, stream).is_err() {
                    eprintln!("Interrupted pilot adapter request");
                }
            }
        });
        Ok(())
    }

    fn handle<T: serde::de::DeserializeOwned>(
        pool: &db::Pool,
        dispatch: &impl Fn(&mut Client, T) -> Result<Value>,
        mut stream: UnixStream,
    ) -> Result<()> {
        stream.set_read_timeout(Some(Duration::from_secs(10)))?;
        stream.set_write_timeout(Some(Duration::from_secs(10)))?;
        let req = read_frame(&stream)?;
        let result = serde_json::from_slice::<T>(&req)
            .map_err(anyhow::Error::from)
            .and_then(|op| dispatch(&mut *pool.get()?, op));
        let reply = match result {
            Ok(value) => json!({"result":value}),
            Err(err) => {
                // Never log a SQL detail, an adapter payload or raw provider output.
                if let Some(db) = err
                    .downcast_ref::<postgres::Error>()
                    .and_then(|e| e.as_db_error())
                {
                    eprintln!("Pilot adapter SQL error {}", db.code().code());
                } else {
                    eprintln!("Pilot adapter request declined");
                }
                json!({"error":"Adapter request failed"})
            }
        };
        send(&mut stream, &reply)
    }

    fn dispatch(&self, client: &mut Client, policies: &[Policy], op: Adapter) -> Result<Value> {
        let base = policies;
        let active;
        let policies = if matches!(
            &op,
            Adapter::NextMail(_)
                | Adapter::UsageStart(_)
                | Adapter::Analysis { .. }
                | Adapter::Capture { .. }
                | Adapter::SimilarityNext { .. }
        ) {
            active = settings::policies(client, base)?;
            active.as_slice()
        } else {
            base
        };
        match op {
            Adapter::Config => Ok(json!(base)),
            Adapter::SeedSettings { descriptions } => settings::seed(client, base, descriptions),
            Adapter::SourceSettings => {
                let mut value = settings::accounts(client)?;
                value["workspace_id"] = client
                    .query_one("SELECT slack_catalog->'workspace_id' FROM pilot.live", &[])?
                    .get::<_, Option<Value>>(0)
                    .unwrap_or_default();
                Ok(value)
            }
            Adapter::SlackCatalog {
                workspace_id,
                workspace,
                conversations,
            } => settings::catalog(client, workspace_id, workspace, conversations),
            Adapter::SlackThread(row) => {
                let mut tx = client.transaction()?;
                let result = slack::ingest(&mut tx, row)?;
                tx.commit()?;
                Ok(result)
            }
            Adapter::AccountMail(request) => {
                accounts::mail(client, request, finance::enabled(policies))
            }
            Adapter::AccountCalendar(request) => accounts::calendar(client, request),
            Adapter::SimilarityNext { model, preparation } => {
                similarity::next(client, policies, &model, &preparation)
            }
            Adapter::SimilarityFinish(result) => similarity::finish(client, result),
            Adapter::Feeds => Ok(client
                .query_one(
                    "SELECT jsonb_build_object(
                'registered',EXISTS(SELECT 1 FROM pilot.register),
                'imported', imported_at IS NOT NULL,
                'calendar',calendar_requested IS NOT NULL) FROM pilot.live",
                    &[],
                )?
                .get(0)),
            Adapter::Inventory {
                max_uid,
                validity,
                classify_from,
                binding,
            } => intake::inventory(
                client,
                max_uid,
                validity,
                &classify_from,
                binding.as_deref(),
            ),
            Adapter::Capture { rows } => intake::capture(client, policies, rows),
            Adapter::Imported => {
                let mut tx = client.transaction()?;
                tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
                let first = tx.execute("UPDATE pilot.live SET imported_at=now(),mail_checked=now() WHERE imported_at IS NULL",&[])?;
                if first == 0 {
                    tx.execute("UPDATE pilot.live SET mail_checked=now()", &[])?;
                } else if finance::enabled(policies) {
                    finance::backfill(&mut tx)?;
                }
                tx.commit()?;
                Ok(json!(true))
            }
            Adapter::NextMail(eligibility) => intake::next(client, policies, &eligibility),
            Adapter::NextBackfill { limit } => backfill::next(client, limit),
            Adapter::BackfillResults { rows } => backfill::finish(client, rows),
            Adapter::Analysis { rows } => intake::analyze(client, policies, rows),
            Adapter::NextThreads(eligibility) => jobs::next_threads(client, &eligibility),
            Adapter::Threads { rows } => jobs::threads(client, rows),
            Adapter::NextTasks(eligibility) => jobs::next_tasks(client, &eligibility),
            Adapter::UsageStart(request) => usage::start(client, request, policies),
            Adapter::UsageFinish(request) => usage::finish(client, request),
            Adapter::InferenceStatus {
                mode,
                revision,
                blocked,
            } => usage::status(client, &mode, revision.as_deref(), blocked),
            Adapter::InferenceAllowance => {
                Ok(json!(usage_limits::allowed(client, false, Uuid::nil())?))
            }
            Adapter::InferenceState => Ok(client
                .query_one(
                    "SELECT jsonb_build_object(
                'revision',inference_revision,'blocked',inference_blocked) FROM pilot.live",
                    &[],
                )?
                .get(0)),
            Adapter::NextDraft(eligibility) => drafts::next(client, self, &eligibility),
            Adapter::DraftResult {
                id,
                revision,
                result,
                retry_seconds,
            } => drafts::generated(client, id, revision, result, retry_seconds),
            Adapter::Task { result } => jobs::task(client, result),
            Adapter::Delay(request) => jobs::delay(client, request),
            Adapter::Flags => intake::flags(client),
            Adapter::Seen { rows } => intake::seen(client, rows),
            Adapter::FlagResult {
                id,
                revision,
                verified,
                exception,
            } => intake::flag_result(client, &id, revision, verified, exception),
            Adapter::Register { rows } => {
                register::import(client, rows, finance::enabled(policies))
            }
            Adapter::Calendar {
                context,
                name,
                events,
            } => calendar::import(client, policies, &context, &name, events),
            Adapter::Fetchmail { report } => self.fetchmail.record(client, report),
            Adapter::MailSync { report } => {
                ensure!(
                    report.interval_seconds > 0
                        && report.checked_at > 0
                        && report
                            .last_success
                            .map_or(!report.ok, |t| (1..=report.checked_at).contains(&t)),
                    "Invalid mailbox sync report"
                );
                let mut last = self.mail_sync.lock().unwrap();
                if *last != Some(report) {
                    client.execute("UPDATE pilot.changes SET generation=generation+1", &[])?;
                    *last = Some(report);
                }
                Ok(json!(true))
            }
            Adapter::Check { component, ok } => {
                ensure!(
                    matches!(
                        component.as_str(),
                        "calendar"
                            | "flags"
                            | "mail"
                            | "model"
                            | "task"
                            | "draft"
                            | "register"
                            | "worker"
                            | "similarity"
                            | "inference"
                            | "accounts"
                            | "slack"
                    ),
                    "Unknown component"
                );
                client.execute("UPDATE pilot.live SET worker_checked=now(),
                    problems=CASE WHEN $2 THEN problems-$1::text ELSE problems||jsonb_build_object($1::text,true) END,
                    mail_checked=CASE WHEN $2 AND $1='mail' THEN now() ELSE mail_checked END,
                    flags_checked=CASE WHEN $2 AND $1='flags' THEN now() ELSE flags_checked END,
                    calendar_requested=CASE WHEN $2 AND $1='calendar' THEN NULL ELSE calendar_requested END,
                    calendar_checked=CASE WHEN $2 AND $1='calendar' THEN now() ELSE calendar_checked END",
                    &[&component,&ok])?;
                Ok(json!(true))
            }
        }
    }
}

pub(super) fn schedule(client: &mut Client) -> Result<()> {
    drafts::expire(client)?;
    let timezone = super::agenda::timezone();
    client.execute("WITH local AS (SELECT now() AT TIME ZONE $1 AS ts)
        UPDATE pilot.contexts SET requested_at=now(),last_day=local.ts::date
        FROM local WHERE NOT archived AND update_at<=local.ts::time AND (last_day IS NULL OR last_day<local.ts::date)",
        &[&timezone])?;
    Ok(())
}

pub(super) fn request(tx: &mut Transaction, context: Option<&str>) -> Result<()> {
    tx.execute("UPDATE pilot.contexts SET requested_at=now()
        WHERE NOT archived AND ($1::text IS NULL OR name=$1) AND (requested_at IS NULL
          OR EXISTS(SELECT 1 FROM pilot.instructions n JOIN pilot.issues i ON i.id=n.issue_id
            WHERE i.context=name AND n.consumed_at IS NULL AND n.created_at>requested_at)
          OR EXISTS(SELECT 1 FROM pilot.issues WHERE context=name AND note_pending AND note_changed>requested_at))",
        &[&context])?;
    Ok(())
}

pub(super) fn review(
    tx: &mut Transaction,
    review: &super::Review,
    policies: &[Policy],
) -> Result<()> {
    intake::review(tx, review, policies)?;
    if matches!(
        super::parse_line(&review.line)?.0,
        "ignore" | "ignore-sender" | "wrong-context" | "add-context"
    ) {
        similarity::cleanup(tx)?;
    }
    Ok(())
}
