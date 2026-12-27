//! Private sessions. All reader decisions go through state.sock. A distinct,
//! non-forwarded socket accepts the coordinator's authenticated operations.
use super::{Snapshot, db, live, policy::Policy, read_frame, send, session_tools};
use anyhow::{Context, Result, bail, ensure};
use postgres::{Client, GenericClient};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::os::unix::fs::{DirBuilderExt, FileTypeExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, mpsc};
use std::thread;
use std::time::Duration;
use uuid::Uuid;

mod activity;
mod lifecycle;
mod provision;
mod registry;
mod writers;
pub(super) use registry::{enroll, ensure_clear};
mod reviews;
mod tools;
pub(super) use tools::Guard;
mod catalog;

const DENIED: &str = "Session unavailable or no longer authorized";
const LOCK: &str = "SELECT pg_advisory_xact_lock(18720027)";

fn hash(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Mapping {
    workspace: Uuid,
    generation: Uuid,
    route: String,
    providers: Vec<String>,
    repository: Option<String>,
    #[serde(default)]
    calendar_details: bool,
    #[serde(default)]
    read_only: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Config {
    version: u8,
    capacity: i64,
    #[serde(default)]
    contexts: BTreeMap<String, Mapping>,
    installation: Option<registry::Installation>,
}

struct Installed {
    config: Config,
    file: PathBuf,
    fingerprint: String,
    root: PathBuf,
    last_clean: Mutex<Option<std::time::Instant>>,
}

#[derive(Clone, Default)]
pub(super) struct Sessions(Option<Arc<Installed>>);

#[derive(Deserialize, Serialize, Clone, Copy)]
#[serde(deny_unknown_fields)]
pub(super) struct Claim {
    pub lease: Uuid,
    pod: Uuid,
    generation: Uuid,
}

pub(super) struct Scope {
    claim: Claim,
    context: String,
    provider: String,
    workspace: Uuid,
    readonly: bool,
    calendar_details: bool,
    repository: Option<String>,
}

use mrassistant_transport::reader::Session as Reader;

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Internal {
    Provision {
        action: provision::Provision,
    },
    Manager {
        action: lifecycle::Manager,
    },
    Authorize {
        claim: Claim,
        provider: String,
        epoch: Option<Uuid>,
    },
    Start {
        claim: Claim,
    },
    Check {
        claim: Claim,
    },
    Tool {
        claim: Claim,
        action: String,
        args: Value,
        request: Uuid,
        proof: Option<Uuid>,
    },
    Usage {
        claim: Claim,
        record: lifecycle::Usage,
    },
    GitSetup {
        action: writers::Setup,
    },
    Writer {
        writer: String,
        action: writers::Writer,
    },
    Git {
        writer: Option<String>,
        receipt: Option<Uuid>,
        generation: Option<Uuid>,
        action: reviews::Git,
    },
}

impl Sessions {
    pub fn configure(
        client: &mut Client,
        catalog: &[Policy],
        home: &Path,
        policy: Option<PathBuf>,
        shared_tools: bool,
    ) -> Result<Self> {
        let Some(file) = policy else {
            ensure!(
                client
                    .query_opt(
                        "SELECT 1 FROM pilot.workspaces WHERE route <> 'legacy' UNION ALL SELECT 1 FROM pilot.workspace_installation LIMIT 1",
                        &[]
                    )?
                    .is_none(),
                "A registered workspace needs an explicit session policy"
            );
            return Ok(Self::default());
        };
        let raw = fs::read(&file)?;
        let config: Config = serde_json::from_slice(&raw)?;
        ensure!(
            (1..=16).contains(&config.capacity)
                && ((config.version == 1 && config.installation.is_none())
                    || (config.version == 2
                        && config.installation.is_some()
                        && config.contexts.is_empty())),
            "Invalid session configuration"
        );
        let mut workspaces = HashSet::new();
        let mut generations = HashSet::new();
        let mut tx = client.transaction()?;
        tx.query_one(LOCK, &[])?;
        if let Some(policy) = &config.installation {
            ensure!(
                !policy.automatic || !shared_tools,
                "Shared session sockets have retired. Use the private transfer directory."
            );
            registry::configure(&mut tx, catalog, policy)?;
        } else {
            ensure!(
                tx.query_opt("SELECT FROM pilot.workspace_installation", &[])?
                    .is_none(),
                "Restore the multi-workspace configuration"
            );
            for (context, mapping) in &config.contexts {
                let item = catalog
                    .iter()
                    .find(|p| p.name == *context && p.has("Session"))
                    .context(DENIED)?;
                ensure!(
                    !mapping.workspace.is_nil()
                        && !mapping.generation.is_nil()
                        && workspaces.insert(mapping.workspace)
                        && generations.insert(mapping.generation)
                        && matches!(mapping.route.as_str(), "pod" | "disabled" | "legacy")
                        && !mapping.providers.is_empty()
                        && mapping.providers.len() <= 2
                        && mapping.providers.iter().collect::<HashSet<_>>().len()
                            == mapping.providers.len()
                        && mapping
                            .providers
                            .iter()
                            .all(|v| v == "vibe" || (v == "codex" && !item.gdpr_strict))
                        && mapping.repository.as_ref().is_none_or(|r| r.len() <= 160
                            && r.split('/').count() == 2
                            && r.split('/').all(|s| !s.is_empty()
                                && s.bytes().all(
                                    |b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_')
                                ))),
                    "Invalid session binding for {context}"
                );
                let value = json!(mapping);
                if let Some(row) = tx.query_opt("SELECT workspace,generation,policy,strict FROM pilot.workspaces WHERE context=$1 FOR UPDATE", &[context])? {
                ensure!(mapping.workspace==row.get::<_,Uuid>(0), "Session storage identity changed");
                let previous:Value = row.get(2);
                ensure!(previous["repository"]==value["repository"] || previous["repository"].is_null(),
                        "Repository change requires an explicit migration");
                if previous==value && row.get::<_,bool>(3)==item.gdpr_strict { continue; }
                ensure!(mapping.generation!=row.get::<_,Uuid>(1), "Change the session policy generation");
                ensure!(!row.get::<_,bool>(3) || item.gdpr_strict || mapping.route=="disabled",
                    "Review retained strict data before enabling this route");
                ensure!(tx.query_opt("SELECT 1 FROM pilot.sessions WHERE context=$1 AND state<>'closed'", &[context])?.is_none(),
                        "Stop the active session before changing its route");
            }
                tx.execute("INSERT INTO pilot.workspaces(context,workspace,generation,route,providers,repository,strict,policy)
                        VALUES($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT(context) DO UPDATE SET
                        generation=excluded.generation,route=excluded.route,providers=excluded.providers,
                        repository=excluded.repository,strict=excluded.strict,policy=excluded.policy,changed_at=clock_timestamp()",
                       &[context,&mapping.workspace,&mapping.generation,&mapping.route,&mapping.providers,
                         &mapping.repository,&item.gdpr_strict,&value])?;
            }
            let names: Vec<_> = config.contexts.keys().collect();
            ensure!(tx.query_opt("SELECT 1 FROM pilot.workspaces WHERE route<>'legacy' AND NOT context=ANY($1) LIMIT 1",&[&names])?.is_none(),
                "Missing registered workspace. Restore or explicitly retire its mapping.");
        }
        let root = home.join("session-snapshots");
        if !root.exists() {
            fs::DirBuilder::new().mode(0o700).create(&root)?;
        }
        ensure!(
            root.symlink_metadata()?.is_dir() && root.metadata()?.permissions().mode() & 0o077 == 0,
            "Snapshots must be private"
        );
        tx.commit()?;
        Ok(Self(Some(Arc::new(Installed {
            config,
            file,
            fingerprint: hash(&raw),
            root,
            last_clean: Mutex::new(None),
        }))))
    }

    fn current(&self) -> Result<&Installed> {
        let data = self.0.as_deref().context(DENIED)?;
        ensure!(
            fs::read(&data.file).is_ok_and(|s| hash(&s) == data.fingerprint),
            DENIED
        );
        Ok(data)
    }

    pub fn enabled(&self) -> bool {
        self.0.is_some()
    }

    pub fn legacy(&self, context: &str) -> bool {
        if let Some(policy) = self.0.as_ref().and_then(|v| v.config.installation.as_ref()) {
            return policy.legacy.iter().any(|n| n == context);
        }
        self.0
            .as_ref()
            .and_then(|d| d.config.contexts.get(context))
            .is_none_or(|m| m.route == "legacy")
    }

    pub fn filter_views(&self, policies: &mut [Policy]) {
        if self.dynamic() {
            for item in policies {
                if !self.legacy(&item.name) {
                    item.views.retain(|v| v != "Session");
                }
            }
            return;
        }
        let Some(data) = self.0.as_deref() else {
            return;
        };
        for item in policies {
            if data
                .config
                .contexts
                .get(&item.name)
                .is_some_and(|m| m.route == "disabled")
            {
                item.views.retain(|label| label != "Session");
            }
        }
    }

    pub fn catalog(&self, client: &mut Client, state: &mut Snapshot) -> Result<()> {
        if self.dynamic() {
            let data = self.bindings(client)?;
            for item in &mut state.policies {
                let route = &data["routes"][&item.name]["route"];
                if route == "pod" && !item.has("Session") {
                    item.views.push("Session".into());
                }
            }
            state.status.live.as_mut().context(DENIED)?["workspaces"] = data;
        }
        Ok(())
    }

    pub fn advertise(&self, client: &mut Client, mut catalog: Value) -> Result<Value> {
        let Some(data) = self.0.as_deref() else {
            return Ok(catalog);
        };
        let bindings = if self.dynamic() {
            self.bindings(client)?
        } else {
            Value::Null
        };
        let policies = if catalog.is_array() {
            &mut catalog
        } else {
            &mut catalog["policies"]
        };
        for policy in policies.as_array_mut().into_iter().flatten() {
            let Some(name) = policy["name"].as_str() else {
                continue;
            };
            if self.dynamic() {
                let entry = &bindings["routes"][name];
                if entry["route"] == "legacy" && self.legacy(name) {
                    // The previous v7 client treats a raw Session view as shared.
                    policy["transition_shared"] = json!(true);
                } else {
                    policy["session_route"] = entry["route"].as_str().unwrap_or("disabled").into();
                    policy["session_providers"] = entry["providers"].clone();
                    if let Some(views) = policy["views"].as_array_mut() {
                        views.retain(|v| v != "Session");
                    }
                }
                policy["workspace"] = entry["workspace"].clone();
                policy["catalog_revision"] = bindings["revision"].clone();
                continue;
            }
            let Some(map) = data.config.contexts.get(name) else {
                continue;
            };
            if map.route == "legacy" {
                continue;
            }
            // Older clients must not attempt the Work transport for a migrated context.
            if let Some(views) = policy["views"].as_array_mut() {
                views.retain(|view| view != "Session");
            }
            policy["session_route"] = json!(map.route);
            policy["session_providers"] = json!(map.providers);
        }
        Ok(catalog)
    }

    pub fn status(&self, client: &mut Client) -> Result<Value> {
        lifecycle::summary(client)
    }

    pub fn reader(&self, client: &mut Client, live: &live::Live, value: Value) -> Result<Value> {
        let action: Reader = serde_json::from_value(value)?;
        match action {
            Reader::Open {
                context,
                provider,
                takeover,
                switch_from,
                resume,
            } => self.open(client, &context, &provider, takeover, switch_from, resume),
            Reader::Retry { context } => self.retry(client, &context),
            Reader::Inspect { context } => self.inspect(client, &context),
            Reader::Stop { context, lease } => lifecycle::stop(client, &context, lease),
            Reader::Reviews { context } => reviews::list(client, &context, None),
            Reader::Detail { context, id } => reviews::list(client, &context, Some(id)),
            Reader::Review {
                context,
                id,
                sha256,
                approve,
            } => self.review(client, live, &context, id, &sha256, approve),
        }
    }

    fn internal(&self, client: &mut Client, live: &live::Live, request: Internal) -> Result<Value> {
        match request {
            Internal::Provision { action } => self.provision(client, action),
            Internal::Manager { action } => self.manage(client, action),
            Internal::Authorize {
                claim,
                provider,
                epoch,
            } => {
                let scope = self.authorize(client, claim, true)?;
                ensure!(scope.provider == provider, DENIED);
                if let Some(epoch) = epoch {
                    ensure!(
                        client
                            .query_opt(
                                "SELECT 1 FROM pilot.sessions WHERE id=$1 AND epoch=$2",
                                &[&claim.lease, &epoch]
                            )?
                            .is_some(),
                        DENIED
                    );
                }
                Ok(json!({"ok":true}))
            }
            Internal::Start { claim } => {
                let scope = self.authorize(client, claim, true)?;
                let description:String=client.query_one("SELECT context_settings->'contexts'->$1::text->>'description' FROM pilot.live",
                    &[&scope.context])?.try_get(0).context("Context description unavailable")?;
                Ok(
                    json!({"context":scope.context,"provider":scope.provider,"description":description,"timezone":super::agenda::timezone(),"git":scope.repository.is_some() && !scope.readonly}),
                )
            }
            Internal::Check { claim } => {
                let scope = self.authorize(client, claim, true)?;
                Ok(
                    json!({"read_only":scope.readonly,"git":scope.repository.is_some(),"provider":scope.provider}),
                )
            }
            Internal::Tool {
                claim,
                action,
                args,
                request,
                proof,
            } => {
                let scope = self.authorize(client, claim, false)?;
                self.tool(client, live, &scope, &action, args, request, proof)
            }
            Internal::GitSetup { action } => self.git_setup(client, action),
            Internal::Writer { writer, action } => self.writer(client, &writer, action),
            Internal::Git {
                writer,
                receipt,
                generation,
                action,
            } => self.git(client, writer.as_deref(), receipt, generation, action),
            Internal::Usage { claim, record } => {
                let scope = self.authorize(client, claim, true)?;
                record.save(client, &scope)
            }
        }
    }

    pub fn listen(&self, dir: &Path, live: live::Live, pool: db::Pool) -> Result<()> {
        ensure!(
            self.0.is_some() && dir.symlink_metadata()?.is_dir(),
            "Missing coordinator directory"
        );
        let path = dir.join("session-control.sock");
        if let Ok(meta) = path.symlink_metadata() {
            ensure!(meta.file_type().is_socket(), "Unexpected coordinator file");
            fs::remove_file(&path)?;
        }
        let listener = UnixListener::bind(&path)?;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600))?;
        let (send_stream, recv) = mpsc::sync_channel::<UnixStream>(12);
        let recv = Arc::new(Mutex::new(recv));
        for _ in 0..4 {
            let receiver = recv.clone();
            let this = self.clone();
            let pool = pool.clone();
            let live = live.clone();
            thread::spawn(move || {
                loop {
                    let stream = receiver.lock().unwrap().recv();
                    let Ok(mut stream) = stream else { break };
                    let result = (|| -> Result<Value> {
                        stream.set_read_timeout(Some(Duration::from_secs(8)))?;
                        stream.set_write_timeout(Some(Duration::from_secs(12)))?;
                        let request = serde_json::from_slice(&read_frame(&stream)?)?;
                        this.internal(&mut *pool.get()?, &live, request)
                    })();
                    let response = match result {
                        Ok(value) => json!({"result":value}),
                        Err(e) if e.is::<serde_json::Error>() => {
                            json!({"error":"Invalid session arguments"})
                        }
                        Err(e)
                            if e.is::<postgres::Error>()
                                || e.is::<std::io::Error>()
                                || e.is::<r2d2_postgres::r2d2::Error>() =>
                        {
                            eprintln!("Session control request failed");
                            json!({"error":"Session service unavailable"})
                        }
                        Err(e) => json!({"error":e.to_string()}),
                    };
                    let _ = send(&mut stream, &response);
                }
            });
        }
        thread::spawn(move || {
            for stream in listener.incoming().flatten() {
                let _ = send_stream.try_send(stream);
            }
        });
        Ok(())
    }
}
