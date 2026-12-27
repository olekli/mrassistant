//! The gateway has three fixed TLS destinations. A bridge is a separate process
//! beside state or the mail runtime. Its only backend is a single private socket.
use crate::protocol::{BODY, HEADER, Publication, line};
use crate::reader::{Call, FRAME};
use anyhow::{Context, Result, ensure};
use rustls::pki_types::{CertificateDer, PrivateKeyDer, ServerName, pem::PemObject};
use rustls::{ClientConfig, RootCertStore, ServerConfig, server::WebPkiClientVerifier};
use serde::Deserialize;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{TcpListener, TcpStream, UnixStream};
use tokio::sync::Semaphore;
use tokio::time::timeout;
use tokio_rustls::{TlsAcceptor, TlsConnector};

type Certificates = Vec<CertificateDer<'static>>;
pub type Outbound = tokio_rustls::client::TlsStream<TcpStream>;
pub type Inbound = tokio_rustls::server::TlsStream<TcpStream>;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Identity {
    cert: PathBuf,
    key: PathBuf,
}
impl Identity {
    fn load(&self) -> Result<(Certificates, PrivateKeyDer<'static>)> {
        Ok((certs(&self.cert)?, PrivateKeyDer::from_pem_file(&self.key)?))
    }
}
fn certs(path: &Path) -> Result<Certificates> {
    let list = CertificateDer::pem_file_iter(path)?.collect::<Result<Vec<_>, _>>()?;
    ensure!(!list.is_empty(), "Missing TLS certificate");
    Ok(list)
}
fn roots(path: &Path) -> Result<RootCertStore> {
    let mut store = RootCertStore::empty();
    for cert in certs(path)? {
        store.add(cert)?;
    }
    Ok(store)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Listener {
    pub bind: SocketAddr,
    identity: Identity,
    // Only a loopback test endpoint can omit the proxy client identity.
    clients: Option<Peers>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Peers {
    ca: PathBuf,
    pins: PathBuf,
}

#[derive(Clone)]
pub struct Accept {
    tls: TlsAcceptor,
    pins: Option<Arc<Certificates>>,
}
impl Listener {
    pub fn acceptor(&self, private: bool) -> Result<Accept> {
        ensure!(
            (!private && self.bind.ip().is_loopback()) || self.clients.is_some(),
            "Network listeners require a pinned client identity"
        );
        let (chain, key) = self.identity.load()?;
        let (builder, pins) = if let Some(clients) = &self.clients {
            let verifier = WebPkiClientVerifier::builder_with_provider(
                Arc::new(roots(&clients.ca)?),
                Arc::new(rustls::crypto::aws_lc_rs::default_provider()),
            )
            .build()?;
            (
                ServerConfig::builder_with_provider(Arc::new(
                    rustls::crypto::aws_lc_rs::default_provider(),
                ))
                .with_safe_default_protocol_versions()?
                .with_client_cert_verifier(verifier),
                Some(Arc::new(certs(&clients.pins)?)),
            )
        } else {
            (
                ServerConfig::builder_with_provider(Arc::new(
                    rustls::crypto::aws_lc_rs::default_provider(),
                ))
                .with_safe_default_protocol_versions()?
                .with_no_client_auth(),
                None,
            )
        };
        let mut cfg = builder.with_single_cert(chain, key)?;
        // Validate the actual peer certificate on every new connection.
        cfg.send_tls13_tickets = 0;
        cfg.session_storage = Arc::new(rustls::server::NoServerSessionStorage {});
        Ok(Accept {
            tls: TlsAcceptor::from(Arc::new(cfg)),
            pins,
        })
    }
}
impl Accept {
    pub async fn handshake(&self, socket: TcpStream) -> Result<Inbound> {
        socket.set_nodelay(true)?;
        let conn = timeout(BODY, self.tls.accept(socket)).await??;
        if let Some(pins) = &self.pins {
            let client = conn
                .get_ref()
                .1
                .peer_certificates()
                .and_then(|peers| peers.first())
                .context("Missing peer")?;
            ensure!(pins.contains(client), "Unexpected peer");
        }
        Ok(conn)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Backend {
    host: String,
    port: u16,
}

pub struct Link {
    addr: String,
    sni: ServerName<'static>,
    tls: TlsConnector,
}
impl Backend {
    pub fn link(&self, tls: &TlsConnector) -> Result<Link> {
        let sni = ServerName::try_from(self.host.clone())?;
        ensure!(self.port > 0, "Invalid backend port");
        Ok(Link {
            addr: format!("{}:{}", self.host, self.port),
            sni,
            tls: tls.clone(),
        })
    }
}
pub fn connector(cert: &Identity, ca: &Path) -> Result<TlsConnector> {
    let (chain, key) = cert.load()?;
    let tls = ClientConfig::builder_with_provider(Arc::new(
        rustls::crypto::aws_lc_rs::default_provider(),
    ))
    .with_safe_default_protocol_versions()?
    .with_root_certificates(roots(ca)?)
    .with_client_auth_cert(chain, key)?;
    Ok(TlsConnector::from(Arc::new(tls)))
}
impl Link {
    pub async fn connect(&self) -> Result<Outbound> {
        timeout(BODY, async {
            let socket = TcpStream::connect(&self.addr).await?;
            socket.set_nodelay(true)?;
            self.tls.connect(self.sni.clone(), socket).await
        })
        .await?
        .map_err(Into::into)
    }
    pub async fn call(&self, call: &Call) -> Result<Vec<u8>> {
        timeout(Duration::from_secs(call.timeout()), async {
            let mut conn = self.connect().await?;
            conn.write_all(&call.frame()?).await?;
            line(&mut BufReader::new(conn), FRAME).await
        })
        .await?
    }
}

#[derive(Deserialize, Clone, Copy)]
#[serde(rename_all = "snake_case")]
enum Role {
    Reader,
    Files,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Bridge {
    listener: Listener,
    role: Role,
    socket: PathBuf,
}

impl Bridge {
    pub async fn run(self) -> Result<()> {
        let accept = self.listener.acceptor(true)?;
        let listener = TcpListener::bind(self.listener.bind).await?;
        let permits = Arc::new(Semaphore::new(match self.role {
            Role::Reader => 4,
            Role::Files => 8,
        }));
        let bridge = Arc::new(self);
        loop {
            let (socket, _) = listener.accept().await?;
            let Ok(permit) = permits.clone().try_acquire_owned() else {
                eprintln!("event=saturated resource=bridge");
                continue;
            };
            let accept = accept.clone();
            let bridge = bridge.clone();
            tokio::spawn(async move {
                let _permit = permit;
                if let Ok(stream) = accept.handshake(socket).await
                    && bridge.forward(stream).await.is_err()
                {
                    eprintln!("event=bridge_interrupted");
                }
            });
        }
    }

    async fn forward(&self, stream: Inbound) -> Result<()> {
        let mut conn = BufReader::new(stream);
        let mut backend = timeout(BODY, UnixStream::connect(&self.socket)).await??;
        match self.role {
            Role::Reader => {
                let raw = timeout(BODY, line(&mut conn, FRAME)).await??;
                let call = Call::parse(&raw[..raw.len() - 1])?;
                timeout(Duration::from_secs(call.timeout()), async {
                    backend.write_all(&call.frame()?).await?;
                    let reply = line(&mut BufReader::new(backend), FRAME).await?;
                    conn.write_all(&reply).await?;
                    Ok::<_, anyhow::Error>(())
                })
                .await??;
            }
            Role::Files => {
                let command = timeout(BODY, line(&mut conn, HEADER)).await??;
                if command == b"ARTIFACTS\n" {
                    backend.write_all(&command).await?;
                    // This is a fixed offer/get-or-skip protocol, never a path lookup.
                    tokio::io::copy_bidirectional(&mut conn, &mut backend).await?;
                } else {
                    let upload: Publication = serde_json::from_slice(&command)?;
                    upload.validate()?;
                    timeout(Duration::from_secs(600), async {
                        backend.write_all(&command).await?;
                        let bytes =
                            tokio::io::copy(&mut (&mut conn).take(upload.file.size), &mut backend)
                                .await?;
                        ensure!(bytes == upload.file.size, "Incomplete transfer");
                        let mut end = [0; crate::protocol::COMMIT.len()];
                        conn.read_exact(&mut end).await?;
                        ensure!(end == crate::protocol::COMMIT, "Missing commit");
                        backend.write_all(&end).await?;
                        backend.shutdown().await?;
                        let ack = line(&mut BufReader::new(backend), HEADER).await?;
                        conn.write_all(&ack).await?;
                        Ok::<_, anyhow::Error>(())
                    })
                    .await??;
                }
            }
        }
        timeout(BODY, conn.shutdown()).await??;
        Ok(())
    }
}
