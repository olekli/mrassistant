//! Wire protocol shared by the desktop and gateway. Never put credentials or
//! tickets into a URL, a filename, an error message, or a terminal byte stream.
use crate::reader::{self, FRAME};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::io::{AsyncBufRead, AsyncBufReadExt, AsyncReadExt};
use tokio_tungstenite::tungstenite::protocol::WebSocketConfig;
use url::Url;
use uuid::Uuid;

pub const DISCOVERY: &str = "/.well-known/mrassistant";
pub const CAPS: &str = "/api/v1/capabilities";
pub const RPC: &str = "/api/v1/rpc";
pub const SESSIONS: &str = "/api/v1/sessions";
pub const RENEW: &str = "/api/v1/streams/renew";
pub const UPLOAD: &str = "/api/v1/files/upload";
pub const ARTIFACTS: &str = "/api/v1/files/download";
pub const TERMINAL: &str = "/api/v1/terminal";
pub const PREFIX: &str = "x-mra-protocol";
pub const BINDING: &str = "x-mra-installation";
pub const STREAM: &str = "x-mra-stream";
pub const HEADER: usize = 4096;
pub const CHUNK: usize = 64 * 1024;
pub const MAX_UPLOAD: u64 = 512 * 1024 * 1024;
#[cfg(feature = "gateway")]
pub const COMMIT: &[u8] = b"MRA1 END\n";
pub const BODY: Duration = Duration::from_secs(5);
pub const WS_IDLE: Duration = Duration::from_secs(65);
pub const HEARTBEAT: Duration = Duration::from_secs(20);
pub const MAX_LIFE: u64 = 600;

pub fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

pub fn tls() {
    // All rustls consumers use one crypto provider, including HTTPS discovery.
    let _ = rustls::crypto::aws_lc_rs::default_provider().install_default();
}

pub fn http() -> reqwest::ClientBuilder {
    reqwest::Client::builder()
        .no_proxy()
        .https_only(true)
        .http1_only()
        .connect_timeout(Duration::from_secs(5))
        .redirect(reqwest::redirect::Policy::none())
        // Never repeat an ambiguous POST (even when an upstream closes early).
        .retry(reqwest::retry::never())
}

pub async fn receive(response: reqwest::Response, limit: usize) -> Result<Vec<u8>> {
    ensure!(response.status().is_success(), "remote request rejected");
    read_body(response, limit).await
}

pub async fn read_body(response: reqwest::Response, limit: usize) -> Result<Vec<u8>> {
    ensure!(
        response.content_length().is_none_or(|n| n <= limit as u64),
        "large response"
    );
    let mut response = response;
    let mut data = Vec::new();
    while let Some(bytes) = response.chunk().await? {
        ensure!(bytes.len() <= limit - data.len(), "large response");
        data.extend_from_slice(&bytes);
    }
    Ok(data)
}

pub fn origin(text: &str) -> Result<String> {
    let url = Url::parse(text).ok().context("Expected an HTTPS origin")?;
    let canonical = url.origin().ascii_serialization();
    ensure!(
        url.scheme() == "https"
            && url.host().is_some()
            && text.len() <= 512
            && (text == canonical || text == format!("{canonical}/")),
        "Use an HTTPS origin without a path, credentials or parameters"
    );
    Ok(canonical)
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Metadata {
    pub min_protocol: u8,
    pub max_protocol: u8,
    pub issuer: String,
    pub client_id: String,
    pub audience: String,
}

impl Metadata {
    pub fn validate(&self) -> Result<()> {
        origin(&self.issuer)?;
        ensure!(
            self.min_protocol == 1 && self.max_protocol >= 1,
            "Unsupported server protocol"
        );
        ensure!(
            [&self.client_id, &self.audience]
                .into_iter()
                .all(|s| (1..=96).contains(&s.len())
                    && s.bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))),
            "Invalid OAuth application settings"
        );
        Ok(())
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Transfer {
    pub context: String,
    pub workspace: Uuid,
    pub revision: i64,
    pub ready: bool,
    pub existing: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Capabilities {
    pub protocol: u8,
    pub reader: u8,
    pub installation: String,
    pub subject: Uuid,
    pub expires: u64,
    pub max_frame: usize,
    pub max_upload: u64,
    pub transfers: Vec<Transfer>,
    pub features: Vec<String>,
}

impl Capabilities {
    pub fn validate(&self) -> Result<()> {
        let mut contexts = std::collections::HashSet::new();
        let mut workspaces = std::collections::HashSet::new();
        ensure!(
            self.protocol == 1
                && self.reader == reader::VERSION
                && self.max_frame == FRAME
                && (1..=MAX_UPLOAD).contains(&self.max_upload)
                && reader::digest(&self.installation)
                && !self.subject.is_nil()
                && self.expires > now()
                && self.expires <= now() + MAX_LIFE + 30
                && self.transfers.len() <= 32
                && self.transfers.iter().all(|t| reader::context(&t.context)
                    && t.revision > 0
                    && !t.workspace.is_nil()
                    && contexts.insert(&t.context)
                    && workspaces.insert(t.workspace))
                && ["reader", "sessions", "files"]
                    .iter()
                    .all(|&f| self.features.iter().any(|k| k == f)),
            "Incompatible or expired gateway capabilities"
        );
        Ok(())
    }
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Renewal {
    pub stream: Uuid,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Upload {
    pub op: String,
    pub context: String,
    pub filename: String,
    pub sha256: String,
    pub size: u64,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Publication {
    pub file: Upload,
    pub workspace: Uuid,
    pub revision: i64,
    pub transfer: String,
}

impl Publication {
    #[cfg(feature = "desktop")]
    pub fn bind(file: Upload, binding: &Transfer) -> Result<Self> {
        ensure!(
            binding.ready && file.context == binding.context,
            "Transfer not ready"
        );
        let mut m = Self {
            file,
            workspace: binding.workspace,
            revision: binding.revision,
            transfer: String::new(),
        };
        m.transfer = m.identity();
        m.validate()?;
        Ok(m)
    }
    fn identity(&self) -> String {
        let mut h = Sha256::new();
        for part in [
            self.workspace.to_string(),
            self.revision.to_string(),
            self.file.context.clone(),
            self.file.filename.clone(),
            self.file.size.to_string(),
            self.file.sha256.clone(),
        ] {
            h.update(part.as_bytes());
            h.update([0]);
        }
        format!("{:x}", h.finalize())
    }
    pub fn validate(&self) -> Result<()> {
        let f = &self.file;
        ensure!(
            f.op == "upload"
                && reader::context(&f.context)
                && valid_leaf(&f.filename)
                && f.filename.len() <= 240
                && f.size <= MAX_UPLOAD
                && reader::digest(&f.sha256)
                && !self.workspace.is_nil()
                && self.revision > 0
                && self.identity() == self.transfer,
            "Invalid upload"
        );
        Ok(())
    }
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Receipt {
    pub filename: String,
    pub sha256: String,
    pub size: u64,
    pub transfer: String,
}

impl Receipt {
    pub fn check(&self, publication: &Publication) -> Result<()> {
        let f = &publication.file;
        ensure!(
            self.transfer == publication.transfer
                && self.size == f.size
                && self.sha256 == f.sha256
                && valid_leaf(&self.filename),
            "Invalid upload receipt"
        );
        Ok(())
    }
}

fn valid_leaf(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 255
        && !s.starts_with('.')
        && !s.contains(['/', '\\'])
        && !s.chars().any(char::is_control)
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Offer {
    pub path: String,
    pub context: String,
    pub size: u64,
    pub sha256: String,
}
impl Offer {
    pub fn parse(line: &[u8]) -> Result<Self> {
        ensure!(
            line.len() <= CHUNK
                && line.ends_with(b"\n")
                && !line[..line.len() - 1].contains(&b'\n'),
            "Invalid artifact frame"
        );
        let o: Self = serde_json::from_slice(line)?;
        ensure!(
            reader::context(&o.context)
                && reader::digest(&o.sha256)
                && o.path.len() <= 4096
                && o.path.split('/').all(valid_leaf)
                && o.size <= i64::MAX as u64,
            "Invalid artifact"
        );
        Ok(o)
    }
}

pub async fn line<R: AsyncBufRead + Unpin>(input: &mut R, limit: usize) -> Result<Vec<u8>> {
    let mut frame = Vec::new();
    input
        .take(limit as u64)
        .read_until(b'\n', &mut frame)
        .await?;
    ensure!(frame.ends_with(b"\n"), "Incomplete or large frame");
    Ok(frame)
}

pub fn terminal_len(data: &[u8]) -> Result<usize> {
    ensure!(data.len() >= 5, "Short terminal frame");
    let n = u32::from_be_bytes(data[1..5].try_into()?) as usize;
    ensure!(
        matches!((data[0], n), (b'R', 4) | (b'I', 1..=16384)),
        "Invalid terminal header"
    );
    Ok(n)
}

pub fn terminal_frame(data: &[u8]) -> Result<()> {
    ensure!(
        terminal_len(data)? == data.len() - 5,
        "Invalid terminal length"
    );
    if data[0] == b'R' {
        let rows = u16::from_be_bytes(data[5..7].try_into()?);
        let cols = u16::from_be_bytes(data[7..9].try_into()?);
        ensure!(
            (1..=1024).contains(&rows) && (1..=4096).contains(&cols),
            "Invalid terminal size"
        );
    }
    Ok(())
}

pub fn ws_config(max: usize) -> WebSocketConfig {
    WebSocketConfig::default()
        .read_buffer_size(8192)
        .write_buffer_size(0)
        .max_write_buffer_size(CHUNK * 3)
        .max_message_size(Some(max))
        .max_frame_size(Some(max))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn bounded_terminal() {
        for bad in [
            b"R\0\0\0\x04\0\0\0\x02".as_slice(),
            b"I\0\0\0\x01",
            b"I\0\0\x40\x01",
            b"X\0\0\0\x01x",
        ] {
            assert!(terminal_frame(bad).is_err());
        }
        assert!(terminal_frame(b"R\0\0\0\x04\x04\0\x10\0").is_ok());
        assert!(terminal_frame(b"I\0\0\0\x01x").is_ok());
    }
    #[test]
    fn exact_origin() {
        for bad in [
            "http://example.test",
            "https://user@example.test",
            "https://example.test/a",
            "https://example.test?a=b",
            "https://example.test#x",
            "https://example.test/\n",
        ] {
            assert!(origin(bad).is_err());
        }
        assert_eq!(
            origin("https://example.test/").unwrap(),
            "https://example.test"
        );
    }
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Announcement {
    pub id: Uuid,
    pub offer: Offer,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Choice {
    pub id: Uuid,
    pub get: bool,
}
