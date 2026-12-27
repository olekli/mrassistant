//! Single-installation gateway. No cluster credentials and no mail volume.
mod api;
mod auth;
mod links;
mod streams;

use crate::protocol::*;
use crate::reader::{self, Call, FRAME, Reader};
use anyhow::{Context, Result, ensure};
use hyper::{server::conn::http1, service::service_fn};
use hyper_util::rt::{TokioIo, TokioTimer};
use serde::Deserialize;
use serde_json::Value;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::Semaphore;
use tokio::time::timeout;
use uuid::Uuid;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Config {
    origin: String,
    issuer: String,
    jwks: String,
    issuer_ca: Option<PathBuf>,
    client_id: String,
    audience: String,
    owner: Uuid,
    installation: String,
    // Removing the file or changing its exact contents denies access, including
    // existing streams. Mount as a projected directory, never as a subPath.
    access: PathBuf,
    listener: links::Listener,
    #[serde(default = "default_probe")]
    probe_port: u16,
    identity: links::Identity,
    ca: PathBuf,
    state: links::Backend,
    manager: links::Backend,
    files: links::Backend,
}
pub const fn default_probe() -> u16 {
    19090
}

impl Config {
    fn metadata(&self) -> Metadata {
        Metadata {
            min_protocol: 1,
            max_protocol: 1,
            issuer: self.issuer.clone(),
            client_id: self.client_id.clone(),
            audience: self.audience.clone(),
        }
    }
    fn enabled(&self) -> bool {
        std::fs::read_to_string(&self.access).is_ok_and(|s| s.trim() == self.owner.to_string())
    }
}

struct Gateway {
    cfg: Config,
    authority: auth::Authority,
    state: links::Link,
    manager: links::Link,
    files: links::Link,
    rpc: Semaphore,
    uploads: Semaphore,
    streams: streams::Registry,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Fault {
    Login,
    Denied,
    Invalid,
    Version,
    Missing,
    Conflict,
    TooLarge,
    Throttled,
    Unavailable,
    Timeout,
    Uncertain,
    Rejected,
    InvalidDeadline,
    InvalidSender,
}
impl Gateway {
    fn new(cfg: Config) -> Result<Self> {
        ensure!(
            origin(&cfg.origin)? == cfg.origin && reader::digest(&cfg.installation),
            "Invalid gateway origin or installation"
        );
        let authority = auth::Authority::new(&cfg)?;
        let tls = links::connector(&cfg.identity, &cfg.ca)?;
        Ok(Self {
            state: cfg.state.link(&tls)?,
            manager: cfg.manager.link(&tls)?,
            files: cfg.files.link(&tls)?,
            cfg,
            authority,
            rpc: Semaphore::new(3),
            uploads: Semaphore::new(2),
            streams: Default::default(),
        })
    }

    async fn capabilities(&self, expires: u64) -> Result<Capabilities, Fault> {
        let _slot = self.rpc.try_acquire().map_err(|_| Fault::Throttled)?;
        let request = Call {
            version: reader::VERSION,
            request: Reader::Status {},
        };
        let raw = self
            .state
            .call(&request)
            .await
            .map_err(|_| Fault::Unavailable)?;
        let reply: Value = serde_json::from_slice(&raw).map_err(|_| Fault::Unavailable)?;
        let live = &reply["result"]["live"];
        if reply["version"] != reader::VERSION || live["installation"] != self.cfg.installation {
            return Err(Fault::Version);
        }
        let result = Capabilities {
            protocol: 1,
            reader: reader::VERSION,
            installation: self.cfg.installation.clone(),
            subject: self.cfg.owner,
            expires,
            max_frame: FRAME,
            max_upload: MAX_UPLOAD,
            transfers: serde_json::from_value(live["transfer_bindings"].clone())
                .map_err(|_| Fault::Unavailable)?,
            features: vec!["reader".into(), "sessions".into(), "files".into()],
        };
        result.validate().map_err(|_| Fault::Unavailable)?;
        Ok(result)
    }

    async fn run(self) -> Result<()> {
        let accept = self.cfg.listener.acceptor(false)?;
        ensure!(self.cfg.probe_port > 0, "Invalid probe port");
        let permits = Arc::new(Semaphore::new(48));
        let state = Arc::new(self);
        let health =
            TcpListener::bind((std::net::Ipv4Addr::LOCALHOST, state.cfg.probe_port)).await?;
        let check = state.clone();
        let listening = Arc::new(AtomicBool::new(false));
        let initialized = listening.clone();
        tokio::spawn(async move {
            let probes = Arc::new(Semaphore::new(4));
            while let Ok((mut client, _)) = health.accept().await {
                let Ok(slot) = probes.clone().try_acquire_owned() else {
                    continue;
                };
                // A slow readiness dependency must not also block liveness.
                let check = check.clone();
                let initialized = initialized.clone();
                tokio::spawn(async move {
                    let _slot = slot;
                    let _ = timeout(Duration::from_secs(10), async {
                        let mut cmd = [0u8; 1];
                        if matches!(timeout(BODY, client.read_exact(&mut cmd)).await, Ok(Ok(_)))
                            && (cmd == [0]
                                || (cmd == [1]
                                    && initialized.load(Ordering::Acquire)
                                    && check.cfg.enabled()
                                    && check.authority.ready().await
                                    && check.capabilities(now() + 60).await.is_ok()))
                        {
                            let _ = client.write_all(b"OK").await;
                        }
                    })
                    .await;
                });
            }
        });
        // On a single node the issuer and its proxy may start well after the
        // gateway. Keep only the loopback liveness probe available. Neither
        // readiness nor a public listener may precede successful discovery.
        let mut pause = 10;
        while state.authority.discover().await.is_err() {
            eprintln!("event=issuer_discovery_unavailable retry_seconds={pause}");
            tokio::time::sleep(Duration::from_secs(pause)).await;
            pause = (pause * 2).min(30);
        }
        let listener = TcpListener::bind(state.cfg.listener.bind).await?;
        listening.store(true, Ordering::Release);
        eprintln!("event=gateway_listening protocol=1");
        loop {
            let (socket, _) = listener.accept().await?;
            let Ok(permit) = permits.clone().try_acquire_owned() else {
                eprintln!("event=saturated resource=connections");
                continue;
            };
            let accept = accept.clone();
            let state = state.clone();
            tokio::spawn(async move {
                let _permit = permit;
                let Ok(tls) = accept.handshake(socket).await else {
                    return;
                };
                let mut builder = http1::Builder::new();
                builder
                    .timer(TokioTimer::new())
                    .header_read_timeout(BODY)
                    .max_headers(48)
                    .max_buf_size(32768);
                let service = service_fn(move |request| api::handle(state.clone(), request));
                // Bound stalled response writes too. Upgraded streams are managed separately.
                let _ = timeout(
                    Duration::from_secs(620),
                    builder
                        .serve_connection(TokioIo::new(tls), service)
                        .with_upgrades(),
                )
                .await;
            });
        }
    }
}

pub async fn start(path: &Path, bridge: bool) -> Result<()> {
    tls();
    let raw = std::fs::read(path).context("Cannot read configuration")?;
    if bridge {
        return serde_json::from_slice::<links::Bridge>(&raw)?.run().await;
    }
    let state = Gateway::new(serde_json::from_slice(&raw)?)?;
    state.run().await
}

pub async fn probe(live: bool, port: u16) -> Result<()> {
    let mut conn = TcpStream::connect((std::net::Ipv4Addr::LOCALHOST, port)).await?;
    conn.write_all(&[u8::from(!live)]).await?;
    let mut reply = [0; 2];
    timeout(Duration::from_secs(12), conn.read_exact(&mut reply)).await??;
    ensure!(reply == *b"OK", "Gateway unavailable");
    Ok(())
}
