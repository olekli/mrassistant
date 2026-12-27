//! Opt-in Codex execution. A private stdio bridge owns the lease. Public IDs
//! are selectors, never credentials. The model has no publication authority.
mod client;
mod jobs;
mod publication;

use super::super::policy;
use super::{Live, Policy, db, settings};
use crate::sandbox_wire::{self as wire, Command, Reply, Request};
use anyhow::{Context, Result, bail, ensure};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::{HashMap, HashSet, VecDeque};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard, mpsc};
use std::thread;
use std::time::{Duration, Instant};
use uuid::Uuid;

const DENIED: &str = "Sandbox unavailable for this context.";
const EXPIRED: &str = "Sandbox lease expired. Start a fresh analysis from the original uploads.";
const BUSY: &str = "Sandbox busy. Check sandbox_status before starting more work.";
const CAPACITY: usize = 4;
const HISTORY: usize = 64;

#[derive(Clone, Debug)]
struct Config {
    enabled: bool,
    contexts: HashSet<String>,
    exports: bool,
    reusable: bool,
    idle: u64,
    life: u64,
    max: usize,
}

impl Config {
    fn read(path: &Path) -> Result<Self> {
        let doc = fs::read_to_string(path)?.parse::<toml_edit::DocumentMut>()?;
        let t = doc
            .get("sandbox")
            .and_then(toml_edit::Item::as_table)
            .context(DENIED)?;
        ensure!(
            doc.len() == 1
                && t.iter().all(|(k, _)| matches!(
                    k,
                    "enabled"
                        | "allowed_contexts"
                        | "exports_enabled"
                        | "reuse_verified"
                        | "idle_seconds"
                        | "max_lifetime_seconds"
                        | "max_workspaces"
                )),
            DENIED
        );
        let flag = |name: &str| -> Result<bool> {
            t.get(name)
                .map_or(Ok(false), |v| v.as_bool().context(DENIED))
        };
        let number = |name: &str, max: u64| -> Result<u64> {
            match t.get(name) {
                Some(v) => v
                    .as_integer()
                    .and_then(|i| u64::try_from(i).ok())
                    .filter(|i| (1..=max).contains(i))
                    .context(DENIED),
                None => Ok(max),
            }
        };
        let mut contexts = HashSet::new();
        if let Some(items) = t.get("allowed_contexts") {
            for item in items.as_array().context(DENIED)? {
                let name = item.as_str().context(DENIED)?;
                crate::contexts::validate_id(name)?;
                ensure!(
                    name.len() <= 32
                        && name.as_bytes()[0].is_ascii_lowercase()
                        && contexts.insert(name.to_owned()),
                    DENIED
                );
            }
        }
        let reusable = flag("reuse_verified")?;
        let exports = flag("exports_enabled")?;
        ensure!(!exports || reusable, DENIED);
        let enabled = flag("enabled")?;
        ensure!(!enabled || !contexts.is_empty(), DENIED);
        Ok(Self {
            enabled,
            contexts,
            exports,
            reusable,
            idle: number("idle_seconds", wire::IDLE)?,
            life: number("max_lifetime_seconds", wire::LIFETIME)?,
            max: number("max_workspaces", wire::MAX_PODS as u64)? as usize,
        })
    }
}

struct Access {
    revision: String,
    config: Config,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields, rename_all = "snake_case")]
#[allow(
    clippy::enum_variant_names,
    reason = "Variant names serialize to the public tool protocol"
)]
enum Tool {
    SandboxHello {},
    SandboxRun {
        upload_ids: Option<Vec<String>>,
        workspace_id: Option<Uuid>,
        script: String,
        timeout_seconds: Option<u64>,
    },
    SandboxStatus {
        operation_id: Option<Uuid>,
    },
    SandboxClose {
        workspace_id: Uuid,
    },
    SandboxExport {
        workspace_id: Uuid,
        filename: String,
    },
}

struct Lease {
    context: String,
    revision: String,
    issued: Instant,
    reusable: bool,
    used: HashMap<Uuid, (String, Uuid)>,
    history: VecDeque<Receipt>,
}
struct Receipt {
    id: Uuid,
    submitted: Instant,
    workspace: Uuid,
    kind: &'static str,
    state: &'static str,
    fields: Value,
}
impl Receipt {
    fn pending(&self) -> bool {
        matches!(self.state, "queued" | "staging" | "running")
    }
}

#[derive(Clone)]
struct Workspace {
    id: Uuid,
    lease: Uuid,
    owner: Uuid,
    generation: Uuid,
    born: Instant,
    last: Instant,
    active: Option<Uuid>,
    closing: bool,
    inputs: Value,
}
impl Workspace {
    fn rpc(&self, request_id: Uuid, command: Command) -> Request {
        Request::Access {
            generation: self.generation,
            owner: self.owner,
            workspace_id: self.id,
            request_id,
            command,
        }
    }
    fn remaining(&self, access: &Access) -> u64 {
        access
            .config
            .life
            .saturating_sub(self.born.elapsed().as_secs())
            .min(
                access
                    .config
                    .idle
                    .saturating_sub(self.last.elapsed().as_secs()),
            )
    }
}

#[derive(Default)]
struct Book {
    leases: HashMap<Uuid, Lease>,
    workspaces: HashMap<Uuid, Workspace>,
    exports: VecDeque<publication::Export>,
    generation: Option<Uuid>,
    health: Option<Instant>,
    cleanup_age: u64,
    enabled: bool,
    exports_enabled: bool,
    queued: usize,
    publisher: Option<Instant>,
    failures: u64,
}

impl Book {
    fn ready(&self) -> bool {
        self.enabled
            && self.generation.is_some()
            && self.health.is_some_and(|t| t.elapsed().as_secs() < 15)
    }
    fn can_publish(&self) -> bool {
        self.exports_enabled && self.publisher.is_some_and(|t| t.elapsed().as_secs() < 15)
    }

    fn remove_lease(&mut self, token: Uuid) {
        self.leases.remove(&token);
        for w in self.workspaces.values_mut().filter(|w| w.lease == token) {
            w.closing = true;
        }
    }

    fn revoke(&mut self, context: &str) {
        self.leases.retain(|_, l| l.context != context);
        for w in self.workspaces.values_mut() {
            if !self.leases.contains_key(&w.lease) {
                w.closing = true
            }
        }
        self.exports.retain(|e| e.context != context);
    }

    fn authorize(&self, key: Uuid, context: &str, access: &Access) -> Result<&Lease> {
        self.leases
            .get(&key)
            .filter(|l| {
                l.context == context
                    && l.revision == access.revision
                    && l.issued.elapsed().as_secs() < wire::LIFETIME
                    && l.reusable == access.config.reusable
            })
            .context(EXPIRED)
    }

    fn describe(&self, lease: &Lease, receipt: &Receipt, access: &Access, details: bool) -> Value {
        let mut value =
            json!({"operation_id":receipt.id,"kind":receipt.kind,"status":receipt.state});
        if lease.reusable {
            value["workspace_id"] = json!(receipt.workspace);
            let work = self.workspaces.get(&receipt.workspace);
            value["workspace_status"] = json!(match work {
                Some(w) if w.closing => "closing",
                Some(_) => "open",
                None => "closed",
            });
            if let Some(w) = work.filter(|w| !w.closing) {
                value["expires_in_seconds"] = json!(w.remaining(access));
                if details {
                    value["inputs"] = w.inputs.clone()
                }
            }
        }
        if details || receipt.state == "failed" {
            if let Some(fields) = receipt.fields.as_object() {
                value.as_object_mut().unwrap().extend(fields.clone());
            }
        }
        if receipt.kind == "export" && !receipt.pending() && receipt.state == "pending_review" {
            if let Some(item) = self
                .exports
                .iter()
                .find(|e| e.id == receipt.id && e.context == lease.context)
            {
                value
                    .as_object_mut()
                    .unwrap()
                    .extend(item.summary().as_object().unwrap().clone());
            } else {
                value["status"] = json!("expired");
            }
        }
        value
    }

    fn status(&self, lease: &Lease, access: &Access, id: Option<Uuid>) -> Result<Value> {
        if let Some(id) = id {
            let item = lease
                .history
                .iter()
                .find(|r| r.id == id)
                .context("Unknown or expired operation")?;
            Ok(self.describe(lease, item, access, true))
        } else {
            ensure!(lease.reusable, "An operation ID is required");
            Ok(
                json!({"items":lease.history.iter().rev().map(|r| self.describe(lease,r,access,false)).collect::<Vec<_>>()}),
            )
        }
    }

    fn close(&mut self, token: Uuid, id: Uuid) -> Result<Value> {
        let known = self
            .leases
            .get(&token)
            .is_some_and(|l| l.history.iter().any(|r| r.workspace == id));
        ensure!(known, "Workspace unavailable or expired");
        let Some(workspace) = self.workspaces.get_mut(&id).filter(|w| w.lease == token) else {
            return Ok(json!({"status":"closed","workspace_id":id}));
        };
        workspace.closing = true;
        if let Some(receipt) = self.leases.get_mut(&token).and_then(|l| {
            l.history
                .iter_mut()
                .find(|r| r.workspace == id && r.pending())
        }) {
            receipt.state = "cancelled";
            receipt.fields = Value::Null;
        }
        Ok(json!({"status":"closing","workspace_id":id}))
    }
}

struct Core {
    config_path: PathBuf,
    policy_path: PathBuf,
    catalog: Vec<Policy>,
    pool: db::Pool,
    source: Live,
    controller: client::Controller,
    book: Mutex<Book>,
    tx: mpsc::SyncSender<jobs::Job>,
}

impl Core {
    fn lock(&self) -> Result<MutexGuard<'_, Book>> {
        self.book.lock().map_err(|_| anyhow::anyhow!(DENIED))
    }

    fn access(&self, context: &str) -> Result<Access> {
        let config = Config::read(&self.config_path)?;
        ensure!(config.enabled && config.contexts.contains(context), DENIED);
        // Check the mounted policy as well as the catalog that created the
        // socket. A changed or unreadable policy must never widen access.
        let raw = fs::read_to_string(&self.policy_path)?;
        let current = policy::live_text(&raw)?;
        let allows = |catalog: &[Policy]| {
            catalog
                .iter()
                .any(|p| p.name == context && p.has("Session") && !p.gdpr_strict)
        };
        ensure!(allows(&self.catalog) && allows(&current), DENIED);
        let mut client = self.pool.get()?;
        ensure!(
            allows(&settings::policies(&mut *client, &self.catalog)?),
            DENIED
        );
        ensure!(client.query_opt("SELECT 1 FROM pilot.contexts WHERE name=$1 AND NOT archived AND gdpr_strict IS FALSE",&[&context])?.is_some(),DENIED);
        Ok(Access {
            config,
            revision: wire::digest(raw.as_bytes()),
        })
    }

    fn checked(&self, context: &str) -> Result<Access> {
        self.access(context).map_err(|_| {
            if let Ok(mut book) = self.lock() {
                book.revoke(context)
            }
            anyhow::anyhow!(DENIED)
        })
    }

    fn session(
        &self,
        context: &str,
        tool: Tool,
        token: Option<Uuid>,
        rid: Uuid,
        hash: String,
    ) -> Result<Value> {
        let access = self.checked(context)?;
        let mut book = self.lock()?;
        if matches!(tool, Tool::SandboxHello {}) {
            ensure!(
                token.is_none() && book.ready() && book.leases.len() < 64,
                DENIED
            );
            let key = Uuid::new_v4();
            let reusable = access.config.reusable;
            book.leases.insert(
                key,
                Lease {
                    context: context.to_owned(),
                    revision: access.revision,
                    issued: Instant::now(),
                    reusable,
                    used: Default::default(),
                    history: Default::default(),
                },
            );
            return Ok(
                json!({"lease":key,"reusable":reusable,"exports":access.config.exports && book.can_publish()}),
            );
        }
        let key = token.context(EXPIRED)?;
        let lease = book.authorize(key, context, &access)?;
        match tool {
            Tool::SandboxHello {} => unreachable!(),
            Tool::SandboxStatus { operation_id } => {
                let value = book.status(lease, &access, operation_id)?;
                if !lease.reusable
                    && !matches!(
                        value["status"].as_str(),
                        Some("queued" | "staging" | "running")
                    )
                {
                    book.remove_lease(key)
                }
                Ok(value)
            }
            Tool::SandboxClose { workspace_id } => {
                ensure!(lease.reusable, DENIED);
                book.close(key, workspace_id)
            }
            _ => {
                if let Some((prior, id)) = lease.used.get(&rid) {
                    ensure!(
                        prior == &hash,
                        "Request ID was already used with different arguments"
                    );
                    return book.status(lease, &access, Some(*id));
                }
                ensure!(book.ready(), DENIED);
                self.submit(&mut book, &access, key, tool, rid, hash)
            }
        }
    }
}

#[derive(Clone, Default)]
pub(in super::super) struct Sandbox(Option<Arc<Core>>);

impl Sandbox {
    pub fn start(
        config_path: PathBuf,
        policy_path: PathBuf,
        _sockets: &Path,
        source: Live,
        catalog: Vec<Policy>,
        pool: db::Pool,
    ) -> Self {
        let (tx, rx) = mpsc::sync_channel(CAPACITY);
        let service = Arc::new(Core {
            config_path,
            policy_path,
            catalog,
            pool,
            source,
            controller: client::Controller::from_env(),
            book: Default::default(),
            tx,
        });
        let receiver = Arc::new(Mutex::new(rx));
        for _ in 0..wire::MAX_PODS {
            let rx = receiver.clone();
            let core = service.clone();
            thread::spawn(move || {
                loop {
                    let Ok(job) = rx.lock().unwrap().recv() else {
                        break;
                    };
                    core.execute(job);
                }
            });
        }
        let core = service.clone();
        thread::spawn(move || core.supervise());
        Self(Some(service))
    }

    pub fn publisher(
        &self,
        sockets: &Path,
        sessions: super::super::sessions::Sessions,
        pool: db::Pool,
    ) -> Result<()> {
        if self.0.is_none() && !sessions.enabled() {
            return Ok(());
        }
        let result = publication::start(sockets, self.0.clone(), sessions.clone(), pool);
        if sessions.enabled() {
            result?;
        } else if result.is_err() {
            eprintln!("Sandbox publisher unavailable");
        }
        Ok(())
    }

    fn core(&self) -> Result<&Core> {
        self.0.as_deref().context(DENIED)
    }

    pub fn session(
        &self,
        context: &str,
        action: &str,
        args: Value,
        request_id: Uuid,
        lease: Option<Uuid>,
    ) -> Result<Value> {
        let body = json!({(action):args});
        let hash = wire::digest(&serde_json::to_vec(&body)?);
        self.core()?.session(
            context,
            serde_json::from_value(body)?,
            lease,
            request_id,
            hash,
        )
    }

    pub fn diagnostics(&self) -> Option<Value> {
        let book = self.0.as_ref()?.lock().ok()?;
        Some(json!({
            "enabled":book.enabled,"ready":book.ready(),"exports":book.can_publish(),
            "workspaces":book.workspaces.len(),"queued":book.queued,"failures":book.failures,
            "reason":if !book.enabled {"disabled or invalid configuration"}else if !book.ready(){"controller unavailable"}else{"ready"},
            "cleanup_age_seconds":book.cleanup_age,"pending_reviews":book.exports.iter().filter(|e|e.pending()).count()
        }))
    }

    pub fn advertise(&self, status: &mut super::Status) {
        if let (Some(core), Some(live)) = (&self.0, &mut status.live)
            && let Ok(config) = Config::read(&core.config_path)
            && config.enabled
            && config.exports
        {
            let mut contexts = config.contexts.into_iter().collect::<Vec<_>>();
            contexts.sort();
            live["sandbox_exports"] = json!(contexts);
        }
    }
}
