//! Synchronous RPC used only by the two workers and the lifecycle monitor.
//! One bounded request per TLS connection. No system roots, proxies or retries.
use super::wire::{self, Reply, Request};
use anyhow::{Context, Result, ensure};
use rustls::{ClientConfig, ClientConnection, StreamOwned, pki_types::ServerName};
use std::io::{Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

pub(super) struct Controller {
    address: String,
    tls: PathBuf,
}

impl Controller {
    pub fn from_env() -> Self {
        Self {
            address: std::env::var("MRASSISTANT_SANDBOX_ADDR")
                .unwrap_or_else(|_| format!("{}:8443", wire::SERVER_NAME)),
            tls: std::env::var_os("MRASSISTANT_SANDBOX_TLS")
                .map(PathBuf::from)
                .unwrap_or_else(|| PathBuf::from("/run/sandbox-identity")),
        }
    }

    pub fn call(&self, request: &Request, seconds: u64) -> Result<Reply> {
        let identity = wire::Identity::read(&self.tls)?;
        let config = ClientConfig::builder_with_provider(Arc::new(
            rustls::crypto::aws_lc_rs::default_provider(),
        ))
        .with_protocol_versions(&[&rustls::version::TLS13])?
        .with_root_certificates(identity.roots)
        .with_client_auth_cert(identity.chain, identity.key)?;
        let addr = self
            .address
            .to_socket_addrs()?
            .next()
            .context("Controller unavailable")?;
        let mut socket = TcpStream::connect_timeout(&addr, Duration::from_secs(2))?;
        socket.set_read_timeout(Some(Duration::from_secs(3)))?;
        socket.set_write_timeout(Some(Duration::from_secs(8)))?;
        let mut tls =
            ClientConnection::new(Arc::new(config), ServerName::try_from(wire::SERVER_NAME)?)?;
        tls.complete_io(&mut socket)?;
        let cert = tls
            .peer_certificates()
            .and_then(|c| c.first())
            .context("Controller certificate missing")?;
        ensure!(
            identity.peers.contains(cert),
            "Unexpected controller identity"
        );
        socket.set_read_timeout(Some(Duration::from_secs(seconds)))?;
        let mut stream = StreamOwned::new(tls, socket);
        let frame = serde_json::to_vec(request)?;
        ensure!(frame.len() <= wire::FRAME, "Invalid request size");
        stream.write_all(&(frame.len() as u32).to_be_bytes())?;
        stream.write_all(&frame)?;
        stream.flush()?;
        let mut length = [0; 4];
        stream.read_exact(&mut length)?;
        let length = u32::from_be_bytes(length) as usize;
        ensure!(
            (1..=16 * 1024 * 1024).contains(&length),
            "Invalid reply size"
        );
        let mut reply = vec![0; length];
        stream.read_exact(&mut reply)?;
        Ok(serde_json::from_slice(&reply)?)
    }
}
