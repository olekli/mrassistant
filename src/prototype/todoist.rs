//! Live mirror. The state service holds a single advisory lock across the
//! account cycle, but holds no transaction or task lock during network I/O.
//! An independent socket-only transport contains the provider credential.
use super::{db, tasks};
use anyhow::{Context, Result, bail, ensure};
use clap::{Args, Subcommand};
use postgres::{Client, GenericClient, NoTls, Transaction};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::io::{BufRead, BufReader, Read, Write as _};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::time::Duration;
use uuid::Uuid;
mod journal;
mod merge;
mod model;
mod plan;
mod review;
mod status;
use model::*;
pub(super) use review::resolve;
pub(super) use status::summary;

#[derive(Args)]
pub(super) struct Settings {
    /// Unix socket shared exclusively with the Todoist transport.
    #[arg(
        long,
        env = "MRASSISTANT_TODOIST_SOCKET",
        default_value = "/todoist/adapter.sock"
    )]
    socket: PathBuf,
    #[command(subcommand)]
    action: Action,
}
#[derive(Subcommand)]
enum Action {
    /// Validate the account and summarize the all-context export without publishing anything.
    Preview {
        /// Opt in to a single managed key line and deadline fallback. User text is retained.
        #[arg(long)]
        descriptions: bool,
    },
    /// Approve exactly the reviewed installation, account, contexts and tasks within 30 minutes.
    Enable { approval: String },
    /// Stop new network activity without destroying any links or the queue.
    Pause,
    /// Run one pull and at most one batch, respecting the shared account cooldown.
    Once,
    /// Force a read-only recovery pull without dropping existing bindings.
    Rebaseline,
    /// Release a definitively rejected command after an operator fixes its cause.
    Retry { operation: Uuid },
    /// Show progress and problems without titles, provider data or credentials.
    Status,
}

fn hash(bytes: impl AsRef<[u8]>) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

fn connection(dir: &Path, exclusive: bool) -> Result<Client> {
    let mut db = db::config()?.connect(NoTls)?;
    db::verify(&mut db, dir)?;
    ensure!(
        !exclusive
            || db
                .query_one("SELECT pg_try_advisory_lock(18720003)", &[])?
                .get::<_, bool>(0),
        "A sync is already running"
    );
    ensure!(
        db.query_opt(
            "SELECT FROM pilot.live WHERE NOT EXISTS(SELECT FROM pilot.provider)
        AND NOT EXISTS(SELECT FROM pilot.outbox)",
            &[]
        )?
        .is_some(),
        "Live database required. The old trial cannot be bound here"
    );
    Ok(db)
}

fn exchange(socket: &Path, request: &Value) -> Result<Value> {
    let mut stream = UnixStream::connect(socket).context("Todoist transport unavailable")?;
    stream.set_write_timeout(Some(Duration::from_secs(8)))?;
    stream.set_read_timeout(Some(Duration::from_secs(35)))?;
    let mut data = serde_json::to_vec(request)?;
    data.push(b'\n');
    const CAP: u64 = 64 * 1024 * 1024;
    ensure!(data.len() as u64 <= CAP, "Todoist request too large");
    stream.write_all(&data)?;
    let mut line = Vec::new();
    BufReader::new(stream)
        .take(CAP)
        .read_until(b'\n', &mut line)?;
    ensure!(line.last() == Some(&b'\n'), "Incomplete Todoist response");
    serde_json::from_slice(&line).context("Invalid Todoist response")
}

fn pause_for(tx: &mut impl GenericClient, reason: &str, delay: Option<i64>) -> Result<()> {
    let seconds = delay.map(|n| n.clamp(1, 315360000) as f64);
    tx.execute(
        "UPDATE pilot.todoist_account SET problem=$1,failures=least(failures+1,9),
        retry_after=greatest(retry_after,clock_timestamp()+make_interval(secs=>coalesce($2::float8,
            least(900,30*power(2,failures)))))",
        &[&reason, &seconds],
    )?;
    Ok(())
}

fn wait_gap(db: &mut Client) -> Result<()> {
    let gap:Option<f64>=db.query_one("SELECT extract(epoch FROM
        (attempts[cardinality(attempts)]+interval '1 second'-clock_timestamp()))::float8 FROM pilot.todoist_account",&[])?.get(0);
    if let Some(gap) = gap.filter(|s| *s > 0.0) {
        ensure!(gap < 2.0, "Check account clock");
        std::thread::sleep(Duration::from_secs_f64(gap + 0.002));
    }
    Ok(())
}

fn reserve(db: &mut impl GenericClient, full: bool, push: bool) -> Result<bool> {
    let available=db.execute("WITH recent AS (
        SELECT ARRAY(SELECT t FROM unnest(attempts) t WHERE t>clock_timestamp()-interval '15 minutes') calls,
            ARRAY(SELECT t FROM unnest(baselines) t WHERE t>clock_timestamp()-interval '15 minutes') fulls
        FROM pilot.todoist_account)
        UPDATE pilot.todoist_account a SET attempts=array_append(calls,clock_timestamp()),
          baselines=CASE WHEN $1 THEN array_append(fulls,clock_timestamp()) ELSE fulls END,
          pulls=pulls+(NOT $2)::integer,pushes=pushes+$2::boolean::integer,full_pulls=full_pulls+$1::boolean::integer
        FROM recent WHERE cardinality(calls)<120 AND (NOT $1 OR cardinality(fulls)<8)
          AND (retry_after IS NULL OR retry_after<=clock_timestamp())
          AND (cardinality(calls)=0 OR calls[cardinality(calls)]<=clock_timestamp()-interval '1 second')",&[&full,&push])?;
    if available == 0 {
        pause_for(db, "account budget", Some(900))?;
    }
    Ok(available == 1)
}

fn http(db: &mut Client, socket: &Path, request: Value) -> Result<Value> {
    let result = exchange(socket, &request);
    // Reserve before dispatch so even a crash costs one request. Move the
    // last stamp forward on return so a slow request still gets a full gap.
    db.execute(
        "UPDATE pilot.todoist_account SET attempts[cardinality(attempts)]=clock_timestamp()",
        &[],
    )?;
    let result = result?;
    if let Some(reason) = result["error"].as_str() {
        match reason {
            "cursor rejected" => {
                db.execute("UPDATE pilot.todoist_account SET cursor=NULL", &[])?;
            }
            "rate limited" => pause_for(
                db,
                reason,
                Some(result["retry_after"].as_i64().unwrap_or(900)),
            )?,
            "account changed" | "authorization failed" => pause_for(db, reason, Some(900))?,
            _ => (),
        }
        bail!("Todoist transport rejected the attempt");
    }
    ensure!(result["account"] == request["account"], "Account mismatch");
    Ok(result)
}

fn scope(
    links: &Links,
    inv: &Inventory,
    contexts: Vec<String>,
    cursor: &str,
    account: &str,
    descriptions: bool,
) -> Value {
    let mut request = json!({"op":"pull","account":account,"cursor":cursor,"contexts":contexts,
        "projects":[],"sections":{},"items":{},"descriptions":descriptions,
        "tracked":{"items":inv.items.keys().collect::<Vec<_>>(),"sections":inv.sections.keys().collect::<Vec<_>>()}});
    for (key, l) in links {
        if let Some(id) = &l.remote {
            if matches!(key, Key::Project(_)) {
                request["projects"].as_array_mut().unwrap().push(json!(id));
            } else if let Some(project) = bound(links, &Key::Project(l.context.clone())) {
                request[format!("{}s", key.kind())][id] = json!(project);
            }
        }
    }
    request
}

fn challenge(
    account: &str,
    cat: &Catalog,
    summary: &Value,
    descriptions: bool,
    dir: &Path,
) -> Result<String> {
    Ok(hash(serde_json::to_vec(&(
        std::fs::read(dir.join(".prototype"))?,
        account,
        cat,
        summary,
        descriptions,
    ))?))
}

fn enable(db: &mut Client, dir: &Path, approval: &str) -> Result<Value> {
    let mut tx = db.transaction()?;
    let cat = Catalog::load(&mut tx)?;
    let row = tx
        .query_opt(
            "SELECT account,inventory,descriptions FROM pilot.todoist_account
        WHERE NOT enabled AND preview=$1 AND preview_at>now()-interval '30 minutes' FOR UPDATE",
            &[&approval],
        )?
        .context("Run a new preview before enabling")?;
    let inv: Inventory = serde_json::from_value(row.get(1))?;
    let links = links(&mut tx)?;
    let summary = cat.preview(&inv, &links);
    ensure!(
        summary["ready"] == true
            && challenge(row.get(0), &cat, &summary, row.get(2), dir)? == approval,
        "The export changed or has unresolved warnings. Run a fresh preview"
    );
    tx.execute("UPDATE pilot.todoist_account SET enabled=true,activated=coalesce(activated,now()),preview=NULL,preview_at=NULL,
        next_poll=now(),idle=0",&[])?;
    tx.commit()?;
    Ok(json!({"enabled":true,"contexts":cat.contexts.len()}))
}

fn attempt(db: &mut Client, dir: &Path, socket: &Path, action: &Action) -> Result<Value> {
    let row=db.query_one("SELECT account,enabled,retry_after>now(),cursor,inventory,activated IS NOT NULL,descriptions
        FROM pilot.todoist_account",&[])?;
    let preview = matches!(action, Action::Preview { .. });
    let enabled: bool = row.get(1);
    ensure!(
        preview != enabled,
        "Pause before previewing. Enable before synchronizing"
    );
    ensure!(
        row.get::<_, Option<bool>>(2) != Some(true),
        "Account is in cooldown"
    );
    let existing: bool = row.get(5);
    let descriptions = match action {
        Action::Preview { descriptions } if !existing => *descriptions,
        _ => row.get(6),
    };
    let cursor: Option<String> = row.get(3);
    let full = cursor.is_none() || matches!(action, Action::Rebaseline);
    let mut inv: Inventory = serde_json::from_value(row.get(4))?;
    let known = links(db)?;
    let probe = exchange(socket, &json!({"op":"probe"}))?;
    let account = probe["account"]
        .as_str()
        .filter(|s| s.len() == 64 && s.bytes().all(|c| c.is_ascii_hexdigit()))
        .context("Missing account identity")?;
    if row.get::<_, Option<&str>>(0).is_some_and(|p| p != account) {
        pause_for(db, "account changed", Some(900))?;
        bail!("Account changed. Restore the original credential");
    }
    if !full && probe["verified"] != true {
        wait_gap(db)?;
        ensure!(reserve(db, true, false)?, "Account budget exhausted");
        http(db, socket, json!({"op":"identify","account":account}))?;
    }
    let names: Vec<String> = db
        .query(
            "SELECT name FROM pilot.contexts WHERE NOT archived ORDER BY name",
            &[],
        )?
        .into_iter()
        .map(|r| r.get(0))
        .collect();
    let token = if full {
        "*"
    } else {
        cursor.as_deref().unwrap()
    };
    let req = scope(&known, &inv, names, token, account, descriptions);
    wait_gap(db)?;
    ensure!(reserve(db, full, false)?, "Account budget exhausted");
    let delta = http(db, socket, req)?;
    let next = delta["cursor"]
        .as_str()
        .filter(|s| !s.is_empty() && *s != "*")
        .context("No valid cursor")?;
    let ticket = delta["ticket"].as_str().context("No write ticket")?;
    let recovery = full || delta["full"] == true;
    ensure!(
        !full || delta["full"] == true,
        "Incomplete account baseline"
    );
    inv.apply(&delta, &known)?;
    if !preview && !recovery {
        wait_gap(db)?;
    }
    let mut tx = db.transaction()?;
    let mut cat = Catalog::load(&mut tx)?;
    if preview {
        let mut report = cat.preview(&inv, &known);
        let id = challenge(account, &cat, &report, descriptions, dir)?;
        // A paused account retains its original cursor so its first real
        // poll still sees every pending completion and update.
        tx.execute(
            "UPDATE pilot.todoist_account SET preview=$1,preview_at=now(),account=$2,inventory=$3,
            cursor=CASE WHEN activated IS NULL THEN $4 ELSE cursor END,descriptions=$5,
            failures=0,problem=NULL,retry_after=NULL WHERE NOT enabled",
            &[&id, &account, &json!(inv), &next, &descriptions],
        )?;
        tx.commit()?;
        if report["ready"] == true {
            report["approval"] = json!(id);
        }
        report["sharing"] = json!(
            "All active and future contexts including strict ones. Context and project names, task keys, titles, priorities, schedule, supported deadlines and completion. No mail or notes."
        );
        report["managed_descriptions"] = json!(descriptions);
        return Ok(report);
    }
    let mut current = known.clone();
    cat.provision(&mut current);
    for l in current
        .values_mut()
        .filter(|l| cat.contexts.contains_key(&l.context))
    {
        l.pending = false;
        l.problem = None;
    }
    let mut journal = journal::observe(&mut tx, &cat, &mut current, &inv, &delta)?;
    let merge = merge::reconcile(&mut tx, &mut cat, &known, &mut current, &inv)?;
    let mut batch = plan::plan(&cat, &inv, &mut current, &merge, &mut journal, descriptions);
    let pending = current.values().any(|l| l.pending);
    save_links(&mut tx, &known, &current)?;
    let new_cursor = if journal.rebaseline {
        // The cursor may have been reset while an unknown create was
        // in flight. One fresh baseline can now include its verified ID.
        None
    } else if journal.rewind && !recovery {
        Some(token)
    } else {
        Some(next)
    };
    let idle = !pending
        && merge.updates == 0
        && ["projects", "sections", "items"]
            .iter()
            .all(|k| delta[*k].as_object().is_some_and(|m| m.is_empty()));
    tx.execute("UPDATE pilot.todoist_account SET cursor=$1,inventory=$2,last_pull=now(),failures=0,problem=NULL,
        retry_after=NULL,idle=CASE WHEN $3 THEN least(idle+1,30) ELSE 0 END,
        next_poll=now()+CASE WHEN $3 AND idle>=18 THEN interval '120 seconds'
            WHEN $3 AND idle>=8 THEN interval '60 seconds' ELSE interval '30 seconds' END",
        &[&new_cursor,&json!(inv),&idle])?;
    if recovery || journal.rebaseline || (!batch.is_empty() && !reserve(&mut tx, false, true)?) {
        batch.clear();
    } else {
        journal.record(&mut tx, &batch)?;
    }
    tx.commit()?;
    let mut report = if !batch.is_empty() {
        let commands = batch.iter().map(|w| &w.command).collect::<Vec<_>>();
        let response = http(
            db,
            socket,
            json!({"op":"push","ticket":ticket,"account":account,"commands":commands}),
        )?;
        journal::receipts(db, &batch, &response)?
    } else {
        json!({"submitted":0,"accepted":0})
    };
    report["updated"] = json!(merge.updates);
    report["baseline"] = json!(recovery);
    Ok(report)
}

fn execute(db: &mut Client, dir: &Path, socket: &Path, action: &Action) -> Result<Value> {
    match action {
        Action::Pause => {
            db.execute(
                "UPDATE pilot.todoist_account SET enabled=false,preview=NULL,preview_at=NULL",
                &[],
            )?;
            Ok(json!({"enabled":false}))
        }
        Action::Enable { approval } => enable(db, dir, approval),
        Action::Retry { operation } => {
            ensure!(
                db.execute(
                    "UPDATE pilot.todoist_writes SET state='superseded'
                WHERE id=$1 AND state='held' AND problem LIKE 'Rejected by Todoist (HTTP %'
                 AND received_id IS NULL",
                    &[operation]
                )? == 1,
                "Only definitively rejected requests can be released"
            );
            Ok(json!({"released":true}))
        }
        Action::Status => status::operator(db),
        _ => {
            let result = attempt(db, dir, socket, action);
            if result.is_err()
                && db
                    .query_one(
                        "SELECT enabled AND (retry_after IS NULL OR retry_after<=now())
                AND $1 FROM pilot.todoist_account",
                        &[&!matches!(action, Action::Preview { .. })],
                    )?
                    .get::<_, bool>(0)
            {
                pause_for(db, "sync delayed", None)?;
            }
            result
        }
    }
}

pub(super) fn run(dir: &Path, settings: Settings) -> Result<Value> {
    let mut db = connection(dir, !matches!(settings.action, Action::Status))?;
    execute(&mut db, dir, &settings.socket, &settings.action)
}

pub(super) fn start(dir: &Path, socket: PathBuf, pool: db::Pool) {
    let dir = dir.to_owned();
    std::thread::spawn(move || {
        loop {
            let due=pool.get().ok().and_then(|mut db|db.query_one("SELECT enabled AND (retry_after IS NULL OR retry_after<=now())
            AND (next_poll<=now() OR (last_pull<=now()-interval '30 seconds' AND EXISTS(
              SELECT FROM pilot.issues i JOIN pilot.contexts c ON c.name=i.context AND NOT c.archived
              LEFT JOIN pilot.todoist_links l ON l.kind='item' AND l.local_id=i.id::text
              WHERE i.merged_into IS NULL AND (l.checked_version<>i.revision OR
                 (l.local_id IS NULL AND NOT i.completed AND i.route_message IS NULL AND i.clarification IS NULL)))))
            FROM pilot.todoist_account",&[]).ok()).is_some_and(|r|r.get::<_,Option<bool>>(0)==Some(true));
            if due
                && let Ok(mut db) = connection(&dir, true)
                && execute(&mut db, &dir, &socket, &Action::Once).is_err()
            {
                eprintln!("Todoist poll delayed. Check :sync for details");
            }
            std::thread::sleep(Duration::from_secs(3));
        }
    });
}
