//! Shared client and state service. Fixture mode and live installations are
//! mutually exclusive. Only the live adapter reads the existing mailbox.
use anyhow::{Context, Result, bail, ensure};
use clap::{Args, Subcommand};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::io::{BufRead, BufReader, Read, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::time::Duration;
use uuid::Uuid;

mod agenda;
#[cfg(feature = "prototype-server")]
mod db;
#[cfg(feature = "prototype-server")]
mod live;
mod mail;
mod order_samples;
mod orders;
mod planning;
mod policy;
mod refresh;
mod samples;
#[cfg(feature = "prototype-server")]
mod server;
#[cfg(feature = "prototype-server")]
mod session_tools;
#[cfg(feature = "prototype-server")]
mod sessions;
mod settings_schema;
#[cfg(feature = "prototype-server")]
mod sync;
#[cfg(feature = "prototype-server")]
mod tasks;
#[cfg(feature = "prototype-server")]
mod todoist;
mod ui;

const CONTEXT: &str = "pilot";
const ORDERS: &str = "bestellungen";
const FINANCE: &str = "invoices";
const CONTEXTS: [&str; 4] = [CONTEXT, "studio", "personal", ORDERS];
const VERSION: u8 = 7;
const MAX_FRAME: u64 = 16 * 1024 * 1024;
const DB_ENV: &str = "MRASSISTANT_PROTOTYPE_DATABASE_URL";

#[derive(Args)]
pub struct Options {
    /// Dedicated private directory for this pilot. Use the same path for each command.
    #[arg(long, env = "MRASSISTANT_PROTOTYPE_DIR")]
    dir: PathBuf,
    #[command(subcommand)]
    action: Action,
}

#[derive(Subcommand)]
enum Action {
    /// Create a starter context-policy.toml for live mode without replacing an existing file.
    InitConfig,
    /// Prepare a dedicated PostgreSQL database and private pilot home.
    #[cfg(feature = "prototype-server")]
    Migrate,
    /// Manage the live all-context Todoist mirror on the state host.
    #[cfg(feature = "prototype-server")]
    Todoist(todoist::Settings),
    /// Serve the local socket, optionally synchronizing one private test project.
    #[cfg(feature = "prototype-server")]
    StateServe(Box<server::Settings>),
    /// Install and route the two synthetic messages. Safe to repeat.
    Seed,
    /// Add the optional synthetic conversations and local-only todo history.
    Samples,
    /// Add synthetic orders, invoices and unresolved correspondence. Safe to repeat.
    OrderSamples,
    /// Install local synthetic appointments and task windows after loading sample history.
    CalendarSamples,
    /// Submit a local window or booking change as a JSON object on stdin.
    Plan,
    /// Session status and approvals for the trusted reader only. Read one JSON request from stdin.
    #[command(hide = true)]
    SessionControl,
    /// Print the context policies and the views offered by the service.
    Capabilities {
        /// Apply this client's header order when starting its local panes.
        #[arg(long, hide = true)]
        workspace: bool,
    },
    /// List the exact sender addresses suppressed in this pilot.
    IgnoredSenders,
    /// Remove one exact sender rule for future mail, keeping past decisions.
    AllowSender {
        address: String,
        #[arg(long)]
        request_id: Option<Uuid>,
    },
    /// Index additional synthetic mail placed in the pilot Maildir.
    Ingest,
    /// Open the mail and task panes in the current terminal.
    Ui {
        /// Use the native NeoMutt pager with the pilot action editor.
        #[arg(long)]
        neomutt: bool,
        /// Use Vim-style reader navigation, search and task folds.
        #[arg(long)]
        vim: bool,
    },
    /// NeoMutt's private display filter, called only inside a reader projection.
    #[command(hide = true)]
    PagerBody,
    /// Print the pilot state as JSON, optionally including one message's body.
    List {
        #[arg(long)]
        read: Option<String>,
    },
    /// Review outgoing mail for this context and explicitly confirm delivery.
    Outbox {
        #[arg(long)]
        context: String,
    },
    /// Apply an explicit review to one message at the indicated revision.
    Review {
        message_id: String,
        /// Source context for a move or a work request on shared mail.
        #[arg(long)]
        context: Option<String>,
        #[arg(long)]
        revision: i64,
        /// Reuse on retry, including when the client did not receive a reply.
        #[arg(long)]
        request_id: Option<Uuid>,
        /// Quote the entire line, e.g. 'needs-reply Confirm Friday after 11'.
        line: String,
    },
    /// Edit a task by key, or use a context and revision 0 with 'new-task Title'.
    Edit {
        key: String,
        #[arg(long)]
        revision: i64,
        #[arg(long)]
        request_id: Option<Uuid>,
        line: String,
    },
    /// Create a project in the selected Work session.
    SessionProject {
        #[arg(long)]
        context: String,
        #[arg(long)]
        request_id: Option<Uuid>,
        name: String,
    },
    /// Browse a page of the live archive. A search includes headers and body text.
    Archive {
        #[arg(long, default_value_t = 0)]
        offset: usize,
        #[arg(long, default_value = "")]
        query: String,
        /// Restrict results to messages assigned to this active context.
        #[arg(long)]
        context: Option<String>,
    },
    /// Queue a live context update. The synthetic trial only previews it.
    Update {
        #[arg(long)]
        context: Option<String>,
    },
    /// Run one synchronization now. No production mail or other projects are exported.
    Sync {
        /// Rehearse a lost response after Todoist accepts a synthetic create.
        #[arg(long)]
        discard_create_receipt: bool,
    },
    /// Print database, queue and synchronization health.
    Status,
    /// Print pilot model calls and token counts by activity, context and model.
    Usage {
        /// Rolling duration, for example 7d or 24h.
        #[arg(long, default_value = "7d")]
        since: String,
    },
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Envelope {
    version: u8,
    request: Request,
}

#[path = "../transport/payloads.rs"]
mod payloads;
use payloads::*;

#[derive(Debug, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Request {
    Route {
        id: String,
        from: String,
        fingerprint: String,
        siblings: Vec<String>,
    },
    Ingest {
        message: Box<Incoming>,
        #[serde(default)]
        facts: Value,
        siblings: Vec<String>,
        contexts: Vec<String>,
    },
    List,
    Archive {
        offset: usize,
        query: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        context: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        known: Option<refresh::Known>,
    },
    Bodies {
        ids: Vec<String>,
        #[serde(default, skip_serializing_if = "std::ops::Not::not")]
        details: bool,
    },
    Changes,
    SessionControl {
        operation: Value,
    },
    SandboxExports {
        context: String,
    },
    SandboxReview {
        context: String,
        id: Uuid,
        sha256: String,
        publish: bool,
    },
    AttachmentDownloads,
    AttachmentFetch {
        id: Uuid,
    },
    AttachmentReceived {
        id: Uuid,
        sha256: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        destination: Option<AttachmentDestination>,
    },
    AttachmentFailed {
        id: Uuid,
        reason: AttachmentFailure,
    },
    SlackPosts {
        id: String,
        revision: i64,
    },
    // Only the disposable preview socket implements configuration changes.
    GetSettings,
    SaveSettings {
        revision: i64,
        config: String,
    },
    PreviewContexts {
        generation: i64,
        config: String,
        staged: Vec<(String, String)>,
    },
    IgnoredSenders,
    AllowSender {
        address: String,
        request_id: Uuid,
    },
    RefreshCalendar,
    SessionProject {
        request_id: Uuid,
        context: String,
        name: String,
    },
    Capabilities,
    SampleHistory,
    CalendarSamples,
    Planning(Box<planning::PlanEdit>),
    Review(Review),
    Draft(DraftEdit),
    Contact {
        context: String,
        id: Uuid,
        revision: i64,
    },
    ContactEdit(ContactEdit),
    RecipientNotes {
        context: String,
        recipient: String,
    },
    SaveRecipientNotes(RecipientNotesEdit),
    RejectRecipientNotes {
        request_id: Uuid,
        context: String,
        recipient: String,
        proposal_version: Uuid,
    },
    RecipientDirectory {
        context: String,
    },
    AttachDrafts {
        context: String,
    },
    Outbox {
        context: String,
    },
    Edit(Edit),
    Update {
        context: Option<String>,
    },
    Sync {
        discard_create_receipt: bool,
    },
    Status,
    SyncDetails,
    Usage {
        since: String,
    },
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Incoming {
    id: String,
    fingerprint: String,
    timestamp: i64,
    from: String,
    to: String,
    cc: String,
    date: String,
    subject: String,
    summary: String,
    seen: bool,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    invoice_files: Vec<Document>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    invoice_pending: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Document {
    id: String,
    name: String,
    size: usize,
}

#[derive(Debug, Default, Clone, Serialize, Deserialize)]
struct Ledger {
    orders: Vec<Order>,
    unresolved: Vec<Unresolved>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    documents: Vec<FinanceDocument>,
}

#[derive(Debug, Default, Clone, Serialize, Deserialize)]
struct FinanceDocument {
    key: String,
    kind: String,
    issuer: String,
    number: String,
    date: String,
    total: String,
    payment: String,
    pay_by: Option<String>,
    orders: Vec<String>,
    messages: Vec<String>,
}

impl Ledger {
    fn unmatched_count(&self) -> usize {
        self.unresolved
            .iter()
            .filter(|u| u.state == Association::Unmatched)
            .count()
    }

    fn attention_count(&self) -> usize {
        self.orders
            .iter()
            .filter(|o| !o.attention.is_empty())
            .count()
    }
}

#[derive(Debug, Default, Clone, Serialize, Deserialize)]
struct Order {
    key: String,
    merchant: String,
    items: Vec<OrderItem>,
    amount: String,
    delivery: String,
    expected: Option<String>,
    payment: String,
    pay_by: Option<String>,
    refund: String,
    refund_by: Option<String>,
    invoices: Vec<String>,
    messages: Vec<String>,
    attention: Vec<String>,
    instructions: String,
    active: bool,
}

#[derive(Debug, Default, Clone, Serialize, Deserialize)]
struct OrderItem {
    name: String,
    delivery: String,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    street: String,
    expected: Option<String>,
    received: Option<String>,
    return_by: Option<String>,
    estimated: bool,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    reminder: bool,
    status: String,
    amount: String,
}

impl OrderItem {
    fn arrives_on(&self, day: &str) -> bool {
        matches!(self.delivery.as_str(), "ordered" | "shipped")
            && self.expected.as_deref() == Some(day)
    }

    fn destination(&self) -> &str {
        if self.street.is_empty() {
            "street unknown"
        } else {
            &self.street
        }
    }
}

#[derive(Debug, Default, PartialEq, Eq, Clone, Copy, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
enum Association {
    #[default]
    Unmatched,
    Pending,
    Archived,
    Handled,
}

#[derive(Debug, Default, Clone, Serialize, Deserialize)]
struct Unresolved {
    message_id: String,
    reason: String,
    #[serde(default)]
    state: Association,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Message {
    #[serde(flatten)]
    mail: Incoming,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    slack: Option<SlackThread>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    reply: Option<Reply>,
    thread: String,
    #[serde(default, skip_serializing_if = "std::collections::BTreeMap::is_empty")]
    thread_summaries: std::collections::BTreeMap<String, String>,
    route: String,
    reviewed: bool,
    revision: i64,
    issue: Option<String>,
    contexts: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    excluded_contexts: Vec<String>,
    reviewed_contexts: Vec<String>,
    triage_contexts: Vec<String>,
    note: Option<String>,
    ignored: bool,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    similar_ignored: bool,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    similar_example: bool,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    similarity_pending: bool,
}

/// One reviewable Slack conversation. Large live transcripts are requested
/// by ID and revision on selection, separately from RFC 822 mail.
#[derive(Debug, Clone, Serialize, Deserialize)]
struct SlackThread {
    workspace: String,
    conversation: String,
    reason: String,
    #[serde(default)]
    post_count: usize,
    posts: Vec<SlackPost>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct SlackPost {
    author: String,
    time: String,
    text: String,
    own: bool,
}

/// A task picker only needs the header and revision of an unassigned draft.
#[derive(Serialize, Deserialize)]
struct DraftChoice {
    id: Uuid,
    revision: i64,
    to: String,
    subject: String,
}

/// A task-only message. It has no mailbox UID, MIME source or read flag.
#[derive(Debug, Clone, Serialize, Deserialize)]
struct Reply {
    id: Uuid,
    source: String,
    state: String,
    body: String,
    problem: Option<String>,
    senders: Vec<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    bcc: Option<String>,
}

#[derive(Debug, Serialize, Deserialize)]
struct Item {
    text: String,
    done: bool,
}

#[derive(Debug, Serialize, Deserialize)]
struct Clarification {
    action: String,
    reason: String,
    target: Option<String>,
}

fn branch_token(rows: impl Iterator<Item = (String, i64)>) -> String {
    use sha2::{Digest, Sha256};
    let mut keys: Vec<_> = rows.collect();
    keys.sort_unstable();
    format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(&keys).expect("serializable task keys"))
    )
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct SyncReview {
    id: Uuid,
    field: String,
    kind: String,
    base: Value,
    local: Value,
    remote: Value,
    #[serde(default)]
    affected: Vec<String>,
}

#[derive(Debug, Serialize, Deserialize)]
struct Todo {
    key: String,
    title: String,
    summary: String,
    priority: i16,
    deadline: Option<String>,
    scheduled: Option<String>,
    completed: bool,
    notes: Vec<String>,
    sync: String,
    remote_id: Option<String>,
    context: String,
    revision: i64,
    project: Option<String>,
    parent: Option<String>,
    note: Option<String>,
    checklist: Vec<Item>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    clarification: Option<Clarification>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    sync_reviews: Vec<SyncReview>,
}

#[derive(Debug, Serialize, Deserialize)]
struct Project {
    context: String,
    name: String,
}

#[derive(Debug, Default, Serialize, Deserialize)]
#[serde(default)]
struct Page {
    offset: usize,
    ids: Vec<String>,
    total: usize,
    query: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    context: Option<String>,
    // Older servers reject unexpected request fields. Advertise the
    // optional archive parameter on the initial, unfiltered snapshot.
    context_filter: bool,
    generation: i64,
    compact: bool,
}

#[derive(Debug, Serialize, Deserialize)]
struct Snapshot {
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    slack_preview: bool,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    context_config: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    slack_choices: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    page: Option<Page>,
    #[serde(default)]
    planning: planning::Planning,
    #[serde(default = "policy::defaults")]
    policies: Vec<policy::Policy>,
    #[serde(default)]
    ledger: Ledger,
    messages: Vec<Message>,
    todos: Vec<Todo>,
    projects: Vec<Project>,
    status: Status,
}

#[derive(Debug, Serialize, Deserialize)]
struct Status {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    live: Option<Value>,
    pending: i64,
    #[serde(default)]
    oldest_pending: Option<String>,
    held: i64,
    updates: i64,
    last_sync: Option<String>,
    problem: Option<String>,
    project: Option<String>,
    #[serde(default)]
    retry_after: Option<String>,
    #[serde(default)]
    configured: bool,
    automatic: bool,
}

const ACTIONS: &[&str] = &[
    "needs-reply",
    "needs-action",
    "acknowledge",
    "ignore",
    "ignore-sender",
    "assign-task",
    "wrong-context",
    "add-context",
];

fn parse_line(line: &str) -> Result<(&str, Option<&str>)> {
    ensure!(
        line.len() <= 8192 && !line.chars().any(char::is_control),
        "Use one line of at most 8192 bytes"
    );
    let line = line.trim_start();
    let (action, note) = match line.split_once(char::is_whitespace) {
        Some((action, note)) if !note.trim().is_empty() => (action, Some(note)),
        _ => (line.trim_end(), None),
    };
    let action = if action == "assign-issue" {
        "assign-task"
    } else {
        action
    };
    match action {
        "needs-reply" | "needs-action" | "message-note" => (),
        "unlink-order" | "ack-reminder" => return Ok((action, note.map(str::trim))),
        "ignore" | "ignore-sender" | "ignore-similar" | "unignore-similar" | "acknowledge"
        | "unlink-task" => {
            ensure!(note.is_none(), "{action} takes no argument");
        }
        "assign-task" | "reassign-task" | "wrong-context" | "add-context" | "link-order"
        | "reassign-order" => {
            let target = note.context("Choose a context or task")?;
            return Ok((action, Some(target.trim())));
        }
        _ => bail!("Choose a mail action with Tab"),
    }
    Ok((action, note))
}

fn read_frame(stream: &UnixStream) -> Result<Vec<u8>> {
    let mut frame = Vec::new();
    BufReader::new(stream)
        .take(MAX_FRAME)
        .read_until(b'\n', &mut frame)?;
    ensure!(
        frame.last() == Some(&b'\n'),
        "Incomplete or oversized prototype frame"
    );
    Ok(frame)
}

fn send(stream: &mut UnixStream, value: &impl Serialize) -> Result<()> {
    let mut data = serde_json::to_vec(value)?;
    data.push(b'\n');
    ensure!(data.len() as u64 <= MAX_FRAME, "Prototype frame too large");
    stream.write_all(&data)?;
    Ok(())
}

fn call(dir: &Path, request: Request) -> Result<Value> {
    let mut stream = UnixStream::connect(dir.join("state.sock"))
        .context("Connect to the pilot. Is prototype state-serve running?")?;
    let timeout = if matches!(request, Request::Sync { .. }) {
        240
    } else if matches!(
        request,
        Request::Archive { .. } | Request::Bodies { .. } | Request::List
    ) {
        20
    } else {
        6
    };
    stream.set_read_timeout(Some(Duration::from_secs(timeout)))?;
    stream.set_write_timeout(Some(Duration::from_secs(5)))?;
    send(
        &mut stream,
        &Envelope {
            version: VERSION,
            request,
        },
    )?;
    let reply: Value = serde_json::from_slice(&read_frame(&stream)?)?;
    ensure!(
        reply["version"] == VERSION,
        "Incompatible prototype protocol"
    );
    if let Some(error) = reply["error"].as_str() {
        bail!("{error}");
    }
    reply.get("result").cloned().context("missing pilot result")
}

fn snapshot(dir: &Path) -> Result<Snapshot> {
    Ok(serde_json::from_value(call(dir, Request::List)?)?)
}

fn check_private_dir(dir: &Path) -> Result<()> {
    let meta = dir
        .symlink_metadata()
        .context("Run prototype migrate first")?;
    ensure!(
        meta.is_dir() && meta.permissions().mode() & 0o077 == 0,
        "Use a private pilot directory (mode 0700)"
    );
    Ok(())
}

fn check_dir(dir: &Path) -> Result<()> {
    check_private_dir(dir)?;
    ensure!(
        dir.join(".prototype").is_file(),
        "Missing pilot marker. Run prototype migrate"
    );
    Ok(())
}

/// Cargo installs only the executable. Run the same launcher as a checkout
/// from a private directory, independent of the caller's working directory.
pub fn app(args: Vec<std::ffi::OsString>) -> Result<std::process::ExitCode> {
    let temp = tempfile::Builder::new()
        .prefix("mrassistant-app-")
        .tempdir()?;
    let examples = temp.path().join("examples");
    let launcher = examples.join("pilot/connect.py");
    std::fs::create_dir_all(examples.join("pilot"))?;
    std::fs::create_dir_all(examples.join("prototype"))?;
    std::fs::write(&launcher, include_bytes!("../../examples/pilot/connect.py"))?;
    std::fs::write(
        examples.join("pilot/gateway.py"),
        include_bytes!("../../examples/pilot/gateway.py"),
    )?;
    std::fs::write(
        examples.join("pilot/context_session.py"),
        include_bytes!("../../examples/pilot/context_session.py"),
    )?;
    if args
        .iter()
        .any(|arg| arg == "--install-launcher" || arg == "--install-terminal-launcher")
    {
        std::fs::write(
            examples.join("pilot/macos_launcher.py"),
            include_bytes!("../../examples/pilot/macos_launcher.py"),
        )?;
        std::fs::write(
            examples.join("pilot/mrassistant.icns"),
            include_bytes!("../../examples/pilot/mrassistant.icns"),
        )?;
    }
    std::fs::write(
        examples.join("pilot/artifact_mirror.py"),
        include_bytes!("../session/artifact_mirror.py"),
    )?;
    std::fs::write(
        examples.join("pilot/attachment_downloads.py"),
        include_bytes!("../../examples/pilot/attachment_downloads.py"),
    )?;
    std::fs::write(
        examples.join("pilot/uploads.py"),
        include_bytes!("../../examples/pilot/uploads.py"),
    )?;
    std::fs::write(
        examples.join("pilot/upload_browser.py"),
        include_bytes!("../../examples/pilot/upload_browser.py"),
    )?;
    std::fs::write(
        examples.join("pilot/flatten_attachments.py"),
        include_bytes!("../../examples/pilot/flatten_attachments.py"),
    )?;
    std::fs::write(
        examples.join("prototype/pilot.py"),
        include_bytes!("../../examples/prototype/pilot.py"),
    )?;
    let result = std::process::Command::new("python3")
        .arg("-IB")
        .arg(launcher)
        .arg("--binary")
        .arg(std::env::current_exe()?)
        .args(args)
        .env_remove(DB_ENV)
        .status()
        .context("Start the client with Python 3")?;
    Ok(std::process::ExitCode::from(
        result.code().unwrap_or(1) as u8
    ))
}

pub fn run(options: Options) -> Result<()> {
    let dir = &options.dir;
    if matches!(options.action, Action::InitConfig) {
        return policy::init_config(dir);
    }
    #[cfg(feature = "prototype-server")]
    if matches!(options.action, Action::Migrate) {
        return db::migrate(dir);
    }
    check_dir(dir)?;
    let value = match options.action {
        Action::InitConfig => unreachable!(),
        #[cfg(feature = "prototype-server")]
        Action::Migrate => unreachable!(),
        #[cfg(feature = "prototype-server")]
        Action::Todoist(settings) => todoist::run(dir, settings)?,
        #[cfg(feature = "prototype-server")]
        Action::StateServe(settings) => return server::serve(dir, *settings),
        Action::Seed => mail::ingest(dir, mail::Source::Seed, false)?,
        Action::Samples => mail::ingest(dir, mail::Source::Samples, false)?,
        Action::OrderSamples => mail::ingest(dir, mail::Source::Orders, false)?,
        Action::CalendarSamples => call(dir, Request::CalendarSamples)?,
        Action::Plan => {
            let mut edit: planning::PlanEdit =
                serde_json::from_reader(std::io::stdin().lock().take(MAX_FRAME))?;
            if edit.request_id.is_nil() {
                edit.request_id = Uuid::new_v4();
            }
            call(dir, Request::Planning(Box::new(edit)))?
        }
        Action::SessionControl => {
            let operation = serde_json::from_reader(std::io::stdin().lock().take(16384))?;
            call(dir, Request::SessionControl { operation })?
        }
        Action::Capabilities { workspace } => {
            let mut catalog = call(dir, Request::Capabilities)?;
            if workspace {
                let prefs = ui::preferences::Preferences::load()?;
                let list = if catalog.is_array() {
                    &mut catalog
                } else {
                    &mut catalog["policies"]
                };
                list.as_array_mut()
                    .context("Invalid workspace policies")?
                    .sort_by_key(|policy| prefs.rank(policy["name"].as_str().unwrap_or_default()));
            }
            catalog
        }
        Action::IgnoredSenders => call(dir, Request::IgnoredSenders)?,
        Action::AllowSender {
            address,
            request_id,
        } => call(
            dir,
            Request::AllowSender {
                address,
                request_id: request_id.unwrap_or_else(Uuid::new_v4),
            },
        )?,
        Action::Ingest => mail::ingest(dir, mail::Source::Inbox, false)?,
        Action::Ui { neomutt, vim } => return ui::run(dir, neomutt, vim),
        Action::Outbox { context } => return ui::outbox(dir, &context),
        Action::PagerBody => return ui::pager::display(dir),
        Action::List { read } => {
            let state = snapshot(dir)?;
            let mut view = json!(state);
            if let Some(id) = read {
                let row = state
                    .messages
                    .iter()
                    .find(|row| row.mail.id == id)
                    .context("Message unavailable in pilot")?;
                view["body"] = Value::String(mail::read(dir, row, state.page.is_some())?);
            }
            view
        }
        Action::Review {
            message_id,
            context,
            revision,
            line,
            request_id,
        } => {
            parse_line(&line)?;
            let request_id = request_id.unwrap_or_else(Uuid::new_v4);
            call(
                dir,
                Request::Review(Review {
                    message_id,
                    revision,
                    line,
                    context,
                    request_id,
                }),
            )
            .with_context(|| {
                format!("Review {request_id} was not confirmed. Retry with the same request ID")
            })?
        }
        Action::Edit {
            key,
            revision,
            request_id,
            line,
        } => {
            let request_id = request_id.unwrap_or_else(Uuid::new_v4);
            call(
                dir,
                Request::Edit(Edit {
                    key,
                    revision,
                    request_id,
                    line,
                }),
            )
            .with_context(|| {
                format!("Edit {request_id} was not confirmed. Retry with the same request ID")
            })?
        }
        Action::SessionProject {
            context,
            name,
            request_id,
        } => call(
            dir,
            Request::SessionProject {
                context,
                name,
                request_id: request_id.unwrap_or_else(Uuid::new_v4),
            },
        )?,
        Action::Archive {
            offset,
            query,
            context,
        } => call(
            dir,
            Request::Archive {
                offset,
                query,
                context,
                known: None,
            },
        )?,
        Action::Update { context } => call(dir, Request::Update { context })?,
        Action::Sync {
            discard_create_receipt,
        } => call(
            dir,
            Request::Sync {
                discard_create_receipt,
            },
        )?,
        Action::Status => call(dir, Request::Status)?,
        Action::Usage { since } => call(dir, Request::Usage { since })?,
    };
    println!("{}", serde_json::to_string_pretty(&value)?);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn archive_context_is_optional_on_the_wire() -> Result<()> {
        let legacy = json!({"op":"archive", "offset":80, "query":"receipt"});
        let mut request: Request = serde_json::from_value(legacy.clone())?;
        assert_eq!(json!(request), legacy);
        let Request::Archive { context, .. } = &mut request else {
            unreachable!()
        };
        *context = Some("orders".into());
        assert_eq!(json!(request)["context"], "orders");

        let page: Page = serde_json::from_value(json!({"offset":80, "query":"receipt"}))?;
        assert!(!page.context_filter);
        assert!(page.context.is_none());
        let scoped: Page = serde_json::from_value(json!({
            "context":"orders", "context_filter":true, "ids":["a"], "total":1
        }))?;
        assert!(scoped.context_filter);
        assert_eq!(scoped.context.as_deref(), Some("orders"));
        Ok(())
    }

    #[test]
    fn only_explicit_review_commands_and_verbatim_notes() {
        assert_eq!(
            parse_line("needs-reply  Confirm Friday after 11. ").unwrap(),
            ("needs-reply", Some(" Confirm Friday after 11. "))
        );
        assert_eq!(parse_line("needs-action").unwrap(), ("needs-action", None));
        assert_eq!(parse_line("acknowledge ").unwrap(), ("acknowledge", None));
        assert_eq!(
            parse_line("  needs-action  Check order").unwrap(),
            ("needs-action", Some(" Check order"))
        );
        for line in [
            "",
            "needs-rep",
            "send",
            "acknowledge note",
            "needs-reply\nother",
        ] {
            assert!(parse_line(line).is_err());
        }
    }
}
