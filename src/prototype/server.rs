use super::{
    Envelope, Request, VERSION, db, live, orders,
    policy::{self, Policy, Processor},
    read_frame, send,
    sync::Broker,
};
use anyhow::{Context, Result, ensure};
use clap::Args;
use mrassistant_transport::reader;
use postgres::NoTls;
use rustix::fs::{FlockOperation, flock};
use serde_json::{Value, json};
use std::fs;
use std::os::unix::fs::FileTypeExt;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, mpsc};
use std::thread;
use std::time::Duration;

#[derive(Args)]
pub(super) struct Settings {
    /// Enter persistent live mode with an explicit context catalog.
    #[arg(long, requires = "adapter_dir", conflicts_with = "todoist")]
    live_policy: Option<PathBuf>,
    /// Private directory shared only with the mailbox adapter.
    #[arg(long, requires = "live_policy")]
    adapter_dir: Option<PathBuf>,
    /// Dedicated private socket directory shared only with the outbound mail service.
    #[arg(long, requires = "live_policy")]
    sender_dir: Option<PathBuf>,
    /// Private parent for context-specific MCP sockets. Never share the state socket.
    #[arg(long, requires = "live_policy")]
    session_tools_dir: Option<PathBuf>,
    /// Private context-pod policy and machine-only coordinator socket.
    #[arg(long, requires_all=["live_policy","session_control_dir"], env="MRASSISTANT_SESSION_POLICY")]
    session_policy: Option<PathBuf>,
    #[arg(long, requires = "session_policy", env = "MRASSISTANT_SESSION_CONTROL")]
    session_control_dir: Option<PathBuf>,
    /// Extra v7 reader socket. The bridge mounts only this directory.
    #[arg(
        long,
        requires = "gateway_installation",
        env = "MRASSISTANT_GATEWAY_SOCKET"
    )]
    gateway_socket: Option<PathBuf>,
    /// Public installation ID advertised by status. A replaced installation cannot bind this socket.
    #[arg(
        long,
        requires = "gateway_socket",
        env = "MRASSISTANT_GATEWAY_INSTALLATION"
    )]
    gateway_installation: Option<String>,
    /// Dedicated publication and transfer registration directory for the file runtime.
    #[arg(long, requires = "session_policy", env = "MRASSISTANT_TRANSFER_DIR")]
    transfer_dir: Option<PathBuf>,
    /// Opt in to the isolated Codex controller. Reloaded while running.
    #[arg(
        long,
        requires = "session_tools_dir",
        env = "MRASSISTANT_SANDBOX_CONFIG"
    )]
    sandbox_config: Option<PathBuf>,
    /// Non-secret binding from broker.py. Without this option all work stays local.
    #[arg(long)]
    todoist: Option<PathBuf>,
    /// Private live transport. Initial export requires a separate operator preview and approval.
    #[arg(long, requires = "live_policy", env = "MRASSISTANT_TODOIST_SOCKET")]
    todoist_socket: Option<PathBuf>,
    /// Synchronize only on an explicit 'prototype sync' (useful for rehearsals).
    #[arg(long, requires = "todoist")]
    manual_sync: bool,
    /// Seconds between incremental pulls. New issues wake the sync loop sooner.
    #[arg(long, default_value_t=60, value_parser=clap::value_parser!(u64).range(10..=3600))]
    poll_seconds: u64,
}

struct State<'a> {
    live: Option<live::Live>,
    sandbox: live::sandbox::Sandbox,
    session_tools: bool,
    sessions: super::sessions::Sessions,
    dir: &'a Path,
    installation: String,
    policies: Vec<Policy>,
    pool: db::Pool,
    broker: Option<Broker>,
    wake: Option<mpsc::SyncSender<()>>,
}

impl State<'_> {
    fn dispatch(&self, envelope: Envelope) -> Result<Value> {
        // Old readers treat every incoming message as primary Maildir mail.
        ensure!(
            (5..=VERSION).contains(&envelope.version),
            "Unsupported client version"
        );
        let drafts = envelope.version >= 6;
        let external = envelope.version >= 7;
        let automatic = self.wake.is_some();
        let sync = self.broker.as_ref().map(|_| automatic);
        match &envelope.request {
            Request::SandboxExports { context } => return self.sandbox.exports(context),
            Request::SandboxReview {
                context,
                id,
                sha256,
                publish,
            } => return self.sandbox.review(context, *id, sha256, *publish),
            _ => {}
        }
        // An idle client polling the download queue needs no database connection.
        if let Some(live) = &self.live {
            match &envelope.request {
                Request::AttachmentDownloads => return live.downloads.list(),
                Request::AttachmentReceived {
                    id,
                    sha256,
                    destination,
                } => {
                    return live.downloads.received(*id, sha256, destination.as_ref());
                }
                Request::AttachmentFailed { id, reason } => {
                    return live.downloads.failed(*id, *reason);
                }
                Request::AttachmentFetch { id } => {
                    return live.fetch_attachment(&mut *self.pool.get()?, *id);
                }
                _ => {}
            }
        }
        let mut client = self.pool.get()?;
        let mut active;
        let policies = if self.live.is_some() {
            active = live::settings::policies(&mut *client, &self.policies)?;
            self.sessions.filter_views(&mut active);
            if !external {
                // Older launchers require an actual session for every pane.
                active.retain(|p| p.has("Session") && self.sessions.legacy(&p.name));
                ensure!(
                    !active.is_empty(),
                    "Upgrade the client to use this workspace"
                );
            }
            &active
        } else {
            &self.policies
        };
        let process_orders = policies.iter().any(|p| p.processor == Processor::Orders);
        let live = self.live.as_ref();
        if live.is_some() {
            ensure!(
                !matches!(
                    envelope.request,
                    Request::Route { .. }
                        | Request::Ingest { .. }
                        | Request::SampleHistory
                        | Request::CalendarSamples
                        | Request::Sync { .. }
                        | Request::Planning(_)
                ),
                "This command is unavailable for live data"
            );
        }
        match envelope.request {
            Request::SessionControl { operation } => {
                ensure!(external, "Upgrade the app to control sessions");
                self.sessions
                    .reader(&mut client, live.context("Session unavailable")?, operation)
            }
            Request::SandboxExports { .. } | Request::SandboxReview { .. } => unreachable!(),
            Request::AttachmentDownloads
            | Request::AttachmentFetch { .. }
            | Request::AttachmentFailed { .. }
            | Request::AttachmentReceived { .. } => {
                anyhow::bail!("Attachment downloads require a live connection")
            }
            Request::GetSettings => {
                ensure!(
                    live.is_some() && envelope.version == VERSION,
                    "Settings require the current live client"
                );
                live::settings::read(&mut client)
            }
            Request::SaveSettings { revision, config } => {
                ensure!(
                    live.is_some() && envelope.version == VERSION,
                    "Settings require the current live client"
                );
                live::settings::save(&mut client, &self.policies, revision, config)
            }
            Request::PreviewContexts { .. } => {
                anyhow::bail!("Only available in the local Slack preview")
            }
            Request::SessionProject {
                request_id,
                context,
                name,
            } => super::tasks::project(&mut client, request_id, &context, &name),
            Request::RefreshCalendar => {
                ensure!(live.is_some(), "No live calendar");
                client.execute("UPDATE pilot.live SET calendar_requested=now()", &[])?;
                Ok(json!(true))
            }
            Request::SlackPosts { id, revision } => {
                ensure!(live.is_some() && external, "Update the pilot client");
                live::slack::posts(&mut client, &id, revision)
            }
            Request::Changes => Ok(json!(live::generation(&mut *client)?)),
            Request::IgnoredSenders => {
                let addresses = client
                    .query(
                        "SELECT address FROM pilot.ignored_senders ORDER BY address",
                        &[],
                    )?
                    .into_iter()
                    .map(|r| r.get::<_, String>(0))
                    .collect::<Vec<_>>();
                Ok(json!(addresses))
            }
            Request::AllowSender {
                address,
                request_id,
            } => db::allow_sender(&mut client, &address, request_id),
            Request::Bodies { ids, details } => live.context("No live mailbox")?.bodies(
                &mut client,
                ids,
                live::reader::BodyView::Reader { details },
            ),
            Request::Archive {
                offset,
                query,
                context,
                known,
            } => {
                if let Some(name) = &context {
                    ensure!(
                        policies.iter().any(|p| p.name == *name && p.has("Mail")),
                        "Unknown mail context"
                    );
                }
                let live = live.context("No live mailbox")?;
                let search = live.search(offset, query, context, external)?;
                let mut state = db::list(&mut client, sync, policies, Some(search), drafts)?;
                live.sync_status(&mut state.status);
                self.sandbox.advertise(&mut state.status);
                self.sessions.catalog(&mut client, &mut state)?;
                match known {
                    Some(known) => known.encode(&state),
                    None => Ok(json!(state)),
                }
            }
            Request::Capabilities => self
                .sessions
                .advertise(&mut client, policy::capabilities(policies)),
            Request::Route {
                id,
                from,
                fingerprint,
                siblings,
            } => db::route(&mut client, &id, &fingerprint, &siblings, &from),
            Request::Ingest {
                message,
                facts,
                siblings,
                contexts,
            } => {
                let pending = message.invoice_pending;
                let receipt = db::ingest(
                    &mut client,
                    *message,
                    siblings,
                    contexts,
                    facts,
                    process_orders,
                )?;
                if process_orders && pending {
                    archive(&mut client, self.dir);
                }
                Ok(receipt)
            }
            Request::List => {
                let mut state = db::list(
                    &mut client,
                    sync,
                    policies,
                    live.map(|l| l.search(0, String::new(), None, external))
                        .transpose()?,
                    drafts,
                )?;
                if let Some(live) = live {
                    live.sync_status(&mut state.status);
                }
                self.sandbox.advertise(&mut state.status);
                self.sessions.catalog(&mut client, &mut state)?;
                Ok(json!(state))
            }
            Request::SampleHistory => super::samples::history(&mut client),
            Request::Usage { since } => live::usage::report(&mut client, &since),
            Request::SyncDetails => {
                let live = live.context("Mail sync requires a live connection")?;
                // Keep subjects out of routine snapshots and health checks.
                // Read the counts and their rows from the same point in time.
                let mut tx = client
                    .build_transaction()
                    .isolation_level(postgres::IsolationLevel::RepeatableRead)
                    .read_only(true)
                    .start()?;
                let mut status = db::status(&mut tx, sync)?;
                live::health(&mut tx, &mut status, policies)?;
                live.sync_status(&mut status);
                let mut result = json!(status);
                result["live"]["flag_details"] = live::flag_details(&mut tx)?;
                tx.commit()?;
                Ok(result)
            }
            Request::Status => {
                let mut status = db::status(&mut *client, sync)?;
                if let Some(live) = live {
                    live::health(&mut *client, &mut status, policies)?;
                    live.sync_status(&mut status);
                    let identity = status.live.as_mut().context("Live status unavailable")?;
                    identity["installation"] = json!(self.installation);
                    // An installation without a workspace registry cannot authorize transfers.
                    identity["transfer_bindings"] = json!([]);
                    if let Some(details) = self.sandbox.diagnostics() {
                        status.live.as_mut().context("Live status unavailable")?["sandbox"] =
                            details;
                    }
                    // Never infer upload destinations from existing folders on the laptop.
                    if self.sessions.enabled() {
                        status.live.as_mut().context("Live status unavailable")?["sessions"] =
                            self.sessions.status(&mut client)?;
                    }
                    if self.sessions.dynamic() {
                        let data = self.sessions.bindings(&mut *client)?;
                        let live = status.live.as_mut().context("Live status unavailable")?;
                        live["upload_contexts"] = data["uploads"].clone();
                        live["catalog_revision"] = data["revision"].clone();
                        live["transfer_bindings"] = self.sessions.transfers(&mut client)?;
                    } else if self.session_tools {
                        let contexts: Vec<_> = policies
                            .iter()
                            .filter(|p| p.has("Session"))
                            .map(|p| &p.name)
                            .collect();
                        status.live.as_mut().context("Live status unavailable")?["upload_contexts"] =
                            json!(contexts);
                    }
                }
                Ok(json!(status))
            }
            Request::Review(review) => {
                ensure!(
                    external
                        || !(review.message_id.starts_with("slack:")
                            || review.message_id.starts_with("imap:")),
                    "Update the pilot client to review this source"
                );
                let receipt = db::review(
                    &mut client,
                    &review,
                    process_orders,
                    live.map(|_| policies.as_slice()),
                )?;
                if process_orders
                    && live.is_none()
                    && matches!(
                        receipt["action"].as_str(),
                        Some("add-context" | "wrong-context")
                    )
                {
                    archive(&mut client, self.dir);
                }
                if receipt["created"] == true
                    && let Some(wake) = &self.wake
                {
                    let _ = wake.try_send(());
                }
                Ok(receipt)
            }
            Request::CalendarSamples => super::agenda::samples(&mut client),
            Request::Planning(edit) => super::agenda::edit(&mut client, &edit),
            Request::AttachDrafts { context } => {
                ensure!(drafts && live.is_some(), "Drafts require a live mailbox");
                ensure!(
                    policies.iter().any(|p| p.name == context),
                    "Unknown context"
                );
                live::drafts::attach_choices(&mut client, &context)
            }
            Request::Outbox { context } => {
                ensure!(drafts && live.is_some(), "Outbox requires a live mailbox");
                ensure!(
                    policies.iter().any(|p| p.name == context),
                    "Unknown context"
                );
                live::drafts::outbox(&mut client, &context)
            }
            Request::RecipientNotes { context, recipient } => {
                ensure!(
                    live.is_some() && envelope.version == VERSION,
                    "Recipient notes require the current live client"
                );
                live::drafts::notes::notes(&mut client, &context, &recipient)
            }
            Request::SaveRecipientNotes(edit) => {
                ensure!(
                    live.is_some() && envelope.version == VERSION,
                    "Recipient notes require the current live client"
                );
                live::drafts::notes::save_notes(&mut client, &edit)
            }
            Request::RejectRecipientNotes {
                request_id,
                context,
                recipient,
                proposal_version,
            } => {
                ensure!(
                    live.is_some() && envelope.version == VERSION,
                    "Recipient notes require the current live client"
                );
                live::drafts::notes::reject_notes(
                    &mut client,
                    &context,
                    &recipient,
                    request_id,
                    proposal_version,
                )
            }
            Request::RecipientDirectory { context } => {
                ensure!(
                    live.is_some() && envelope.version == VERSION,
                    "Recipient notes require the current live client"
                );
                live::drafts::notes::directory(&mut client, &context)
            }
            Request::Contact {
                context,
                id,
                revision,
            } => {
                ensure!(drafts, "Update the pilot client");
                let live = live.context("Contact preferences require a live mailbox")?;
                live::drafts::contact::review(&mut client, live, &context, id, revision)
            }
            Request::ContactEdit(edit) => {
                ensure!(
                    drafts && live.is_some(),
                    "Contact preferences require a live mailbox"
                );
                live::drafts::contact::confirm(&mut client, &edit)
            }
            Request::Draft(edit) => {
                ensure!(drafts, "Update the pilot client");
                let live = live.context("Drafts require a live mailbox")?;
                live::drafts::edit(&mut client, edit, live.sender_dir.is_some())
            }
            Request::Edit(edit) => super::tasks::edit(&mut client, &edit),
            Request::Update { context } => {
                let update_orders = policies.iter().any(|p| {
                    p.processor == Processor::Orders
                        && p.on_update
                        && context.as_ref().is_none_or(|name| name == &p.name)
                });
                if update_orders && live.is_none() {
                    archive(&mut client, self.dir);
                }
                db::update(
                    &mut client,
                    context.as_deref(),
                    update_orders,
                    live.is_some(),
                )
            }
            Request::Sync {
                discard_create_receipt,
            } => {
                drop(client);
                ensure!(
                    !discard_create_receipt || !automatic,
                    "Use --manual-sync for a lost receipt rehearsal"
                );
                self.broker
                    .as_ref()
                    .context("No pilot provider configured")?
                    .run(self.dir, discard_create_receipt)
            }
        }
    }

    fn handle(&self, (mut stream, restricted): (UnixStream, bool)) -> Result<()> {
        stream.set_read_timeout(Some(Duration::from_secs(5)))?;
        stream.set_write_timeout(Some(Duration::from_secs(5)))?;
        let raw = read_frame(&stream)?;
        let envelope: Envelope = if restricted {
            // Validate at this boundary even if the gateway is misconfigured.
            let call = reader::Call::parse(&raw[..raw.len() - 1])?;
            serde_json::from_slice(&call.frame()?)?
        } else {
            serde_json::from_slice(&raw)?
        };
        let version = envelope.version;
        let reply = match self.dispatch(envelope) {
            Ok(value) => json!({"version":version, "result":value}),
            Err(err) => json!({"version":version, "error":err.to_string()}),
        };
        send(&mut stream, &reply)
    }

    fn poll(&self, receiver: mpsc::Receiver<()>, interval: Duration) {
        let Some(broker) = &self.broker else { return };
        let mut pause = interval;
        loop {
            let result = broker.run(self.dir, false);
            if let Err(e) = result {
                eprintln!("Pilot sync delayed ({e})");
                pause = (pause * 2).min(Duration::from_secs(900));
            } else {
                pause = interval;
            }
            if matches!(
                receiver.recv_timeout(pause),
                Err(mpsc::RecvTimeoutError::Disconnected)
            ) {
                break;
            }
        }
    }
}

fn archive(client: &mut postgres::Client, dir: &Path) {
    if let Err(error) = db::archive_pending(client, dir) {
        eprintln!("Invoice check delayed ({error})");
    }
}

// Check the local calendar in PostgreSQL so daylight saving changes and
// restarts do not skip a run or duplicate a reminder. No provider calls.
fn reconcile_day(client: &mut postgres::Client, startup: bool, daily: bool) -> Result<()> {
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    let due = daily
        && tx.execute(
            "INSERT INTO pilot.order_schedule(checked_on)
         VALUES (((now() AT TIME ZONE $1::text)-interval '7 hours')::date)
         ON CONFLICT(singleton) DO UPDATE SET checked_on=excluded.checked_on
         WHERE pilot.order_schedule.checked_on < excluded.checked_on",
            &[&super::agenda::timezone()],
        )? != 0;
    if startup || due {
        orders::reconcile(&mut tx)?;
    }
    tx.commit()?;
    Ok(())
}

pub(super) fn serve(dir: &Path, settings: Settings) -> Result<()> {
    // The 0700 pilot directory is the local authentication boundary.
    let lock = fs::File::options()
        .write(true)
        .create(true)
        .truncate(false)
        .open(dir.join("server.lock"))?;
    flock(&lock, FlockOperation::NonBlockingLockExclusive).context("Pilot is already running")?;
    let socket = dir.join("state.sock");
    if let Ok(meta) = socket.symlink_metadata() {
        ensure!(
            meta.file_type().is_socket(),
            "Unexpected path at state.sock"
        );
        fs::remove_file(&socket)?;
    }
    let cfg = db::config()?;
    let mut client = cfg.connect(NoTls)?;
    db::verify(&mut client, dir)?;
    let installation =
        reader::installation(fs::read_to_string(dir.join(".prototype"))?.trim().parse()?);
    let extra = if let Some(path) = settings.gateway_socket {
        ensure!(
            settings.gateway_installation.as_deref() == Some(&installation)
                && path.is_absolute()
                && path != socket,
            "Unexpected gateway installation"
        );
        let parent = path.parent().context("Missing reader socket directory")?;
        ensure!(
            parent != dir && parent.symlink_metadata()?.is_dir(),
            "Use a separate reader socket directory"
        );
        if let Ok(meta) = path.symlink_metadata() {
            ensure!(
                meta.file_type().is_socket(),
                "Unexpected reader socket path"
            );
            fs::remove_file(&path)?;
        }
        let listener = UnixListener::bind(&path)?;
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600))?;
        Some((listener, path))
    } else {
        None
    };
    let live = settings.adapter_dir.map(|dir| live::Live {
        dir,
        sender_dir: settings.sender_dir,
        downloads: Default::default(),
        mail_sync: Default::default(),
        fetchmail: Default::default(),
    });
    let active = live.is_some();
    let mut policies = match &settings.live_policy {
        Some(path) => policy::live(path)?,
        None => policy::load(dir)?,
    };
    if active {
        // Earlier installations could store strict membership in PostgreSQL
        // before the mounted catalog supported this option. A restart with
        // an old catalog must never make that mail accessible to Codex.
        for row in client.query("SELECT name FROM pilot.contexts WHERE gdpr_strict", &[])? {
            let name: &str = row.get(0);
            if let Some(policy) = policies.iter_mut().find(|p| p.name == name) {
                policy.gdpr_strict = true;
            }
        }
    }
    live::configure(&mut client, &policies, active)?;
    if active {
        live::drafts::reset_sender(&mut client)?;
        live::schedule(&mut client)?;
    }
    let daily = policies.iter().any(|p| p.daily);
    let process_orders = policies.iter().any(|p| p.processor == Processor::Orders);
    if process_orders {
        reconcile_day(&mut client, true, daily)?;
        if !active {
            archive(&mut client, dir);
        }
    }
    let broker = settings
        .todoist
        .map(|path| Broker::bind(&mut client, &path))
        .transpose()?;
    drop(client);
    let automatic = broker.is_some() && !settings.manual_sync;
    let (wake, mailbox) = mpsc::sync_channel(1);
    let pool = db::pool(cfg)?;
    let sessions = super::sessions::Sessions::configure(
        &mut *pool.get()?,
        &policies,
        dir,
        settings.session_policy,
        settings.session_tools_dir.is_some(),
    )?;
    let sandbox = match (
        &live,
        settings.sandbox_config,
        &settings.session_tools_dir,
        settings.live_policy,
    ) {
        (Some(live), Some(config), Some(sockets), Some(policy)) => live::sandbox::Sandbox::start(
            config,
            policy,
            sockets,
            live.clone(),
            policies.clone(),
            pool.clone(),
        ),
        _ => Default::default(),
    };
    if let Some(sockets) = settings
        .transfer_dir
        .as_ref()
        .or(settings.session_tools_dir.as_ref())
    {
        sandbox.publisher(sockets, sessions.clone(), pool.clone())?;
    }
    let state = State {
        installation,
        sessions,
        live,
        sandbox,
        session_tools: settings.session_tools_dir.is_some(),
        dir,
        policies,
        pool,
        broker,
        wake: automatic.then_some(wake),
    };
    let listener = UnixListener::bind(&socket)?;
    let stopping = Arc::new(AtomicBool::new(false));
    if let Some(live) = &state.live {
        live.start(state.pool.clone(), state.policies.clone())?;
        if let Some(socket) = settings.todoist_socket {
            super::todoist::start(dir, socket, state.pool.clone());
        }
        if let Some(root) = settings.session_control_dir {
            state
                .sessions
                .listen(&root, live.clone(), state.pool.clone())?;
        }
        if let Some(root) = settings.session_tools_dir {
            super::session_tools::start(
                &root,
                live,
                &state.policies,
                state.pool.clone(),
                &state.sandbox,
                &state.sessions,
            )?;
        }
        // The container runs the service as PID 1. Drain reader requests
        // on SIGTERM, leaving the database sidecar time to checkpoint.
        let mut signals = signal_hook::iterator::Signals::new([signal_hook::consts::SIGTERM])?;
        let stop = Arc::clone(&stopping);
        let second = extra.as_ref().map(|(_, path)| path.clone());
        thread::spawn(move || {
            if signals.forever().next().is_some() {
                stop.store(true, Ordering::Release);
                let _ = UnixStream::connect(socket);
                if let Some(path) = second {
                    let _ = UnixStream::connect(path);
                }
            }
        });
    }
    if process_orders || active {
        let pool = state.pool.clone();
        let dir = dir.to_owned();
        thread::spawn(move || {
            loop {
                thread::sleep(Duration::from_secs(60));
                if let Ok(mut client) = pool.get() {
                    if active {
                        if live::schedule(&mut client).is_err() {
                            eprintln!("Daily update delayed");
                        }
                    } else {
                        archive(&mut client, &dir);
                    }
                    if daily && let Err(error) = reconcile_day(&mut client, false, true) {
                        eprintln!("Order check delayed ({error})");
                    }
                }
            }
        });
    }
    eprintln!("Pilot state ready (automatic sync {automatic})");
    let (queue, rx) = mpsc::sync_channel(16);
    let clients = Mutex::new(rx);
    thread::scope(|scope| {
        if automatic {
            let state = &state;
            scope.spawn(move || state.poll(mailbox, Duration::from_secs(settings.poll_seconds)));
        }
        for _ in 0..4 {
            scope.spawn(|| {
                loop {
                    let stream = clients.lock().unwrap().recv();
                    let Ok(stream) = stream else {
                        break;
                    };
                    if state.handle(stream).is_err() {
                        eprintln!("Invalid or interrupted pilot client connection");
                    }
                }
            });
        }
        if let Some((gateway, _)) = extra {
            let tx = queue.clone();
            let stop = stopping.clone();
            scope.spawn(move || {
                while !stop.load(Ordering::Acquire) {
                    match gateway.accept() {
                        Ok(_) if stop.load(Ordering::Acquire) => break,
                        Ok((client, _)) => {
                            let _ = tx.try_send((client, true));
                        }
                        Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                        Err(_) => thread::sleep(Duration::from_millis(250)),
                    }
                }
            });
        }
        for stream in listener.incoming() {
            if stopping.load(Ordering::Acquire) {
                break;
            }
            match stream {
                Ok(stream) => {
                    if queue.send((stream, false)).is_err() {
                        break;
                    }
                }
                Err(e) => eprintln!("Pilot connection failed ({e})"),
            }
        }
        drop(queue);
    });
    Ok(())
}
