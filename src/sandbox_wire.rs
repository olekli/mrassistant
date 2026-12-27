//! Private, length-prefixed JSON over mutually authenticated TLS. This module
//! is also compiled by the standalone controller. It knows no mail identifiers.
use anyhow::{Context, Result, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use rustls::{
    RootCertStore,
    pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject},
};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::path::Path;
use uuid::Uuid;

pub const FILE: usize = 10 * 1024 * 1024;
pub const TOTAL: usize = 2 * FILE;
pub const FRAME: usize = 28 * 1024 * 1024;
pub const SCRIPT: usize = 16 * 1024;
pub const CAPTURE: usize = 65536;
pub const LIFETIME: u64 = 3600;
pub const IDLE: u64 = 900;
pub const MAX_PODS: usize = 2;
pub const SERVER_NAME: &str = "mrassistant-sandbox.mrassistant-sandbox-control.svc";

pub fn digest(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}

pub fn filename(s: &str) -> bool {
    let letter = |c: char| c.is_ascii_alphanumeric() || "ÄÖÜäöüß".contains(c);
    s.len() <= 160
        && s.chars().next().is_some_and(letter)
        && s.chars().all(|c| letter(c) || " ._()-".contains(c))
        && matches!(
            s.rsplit_once('.'),
            Some((_, "txt" | "csv" | "json" | "pdf"))
        )
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Blob {
    pub size: usize,
    pub sha256: String,
    pub data: String,
}

impl Blob {
    pub fn verify(&self) -> Result<Vec<u8>> {
        ensure!(
            self.size <= FILE && self.data.len() == self.size.div_ceil(3) * 4,
            "Invalid size"
        );
        let bytes = STANDARD.decode(&self.data)?;
        ensure!(
            bytes.len() == self.size && digest(&bytes) == self.sha256,
            "Invalid snapshot"
        );
        Ok(bytes)
    }
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Input {
    pub name: String,
    pub blob: Blob,
}

#[derive(Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum Command {
    Stage {
        files: Vec<Input>,
    },
    Run {
        script: String,
        timeout_seconds: u64,
    },
    Snapshot {
        filename: String,
    },
    Status,
    Close,
}

#[derive(Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum Request {
    Health {
        keep: Option<Vec<Uuid>>,
    },
    Access {
        generation: Uuid,
        owner: Uuid,
        workspace_id: Uuid,
        request_id: Uuid,
        command: Command,
    },
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Output {
    pub stdout: String,
    pub stderr: String,
    pub stdout_truncated: bool,
    pub stderr_truncated: bool,
    pub exit_code: i32,
}

impl Output {
    pub fn decode(&self) -> Result<(Vec<u8>, Vec<u8>)> {
        fn stream(s: &str) -> Result<Vec<u8>> {
            ensure!(s.len() <= CAPTURE.div_ceil(3) * 4, "Invalid capture");
            let bytes = STANDARD.decode(s)?;
            ensure!(bytes.len() <= CAPTURE, "Invalid capture");
            Ok(bytes)
        }
        Ok((stream(&self.stdout)?, stream(&self.stderr)?))
    }
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(tag = "state", rename_all = "snake_case", deny_unknown_fields)]
pub enum Reply {
    Ready {
        generation: Uuid,
        pods: usize,
        cleanup_age: u64,
    },
    Staged,
    Completed {
        output: Output,
    },
    Snapshot {
        blob: Blob,
    },
    Rejected,
    Busy,
    Running,
    Closing,
    Closed,
    Expired,
    TimedOut,
    Unknown,
    Unavailable,
}

// In addition to verifying the certificate chain and the server DNS name,
// pin the permitted leaf certificate(s). Allow overlap during rotation.
pub struct Identity {
    pub roots: RootCertStore,
    pub chain: Vec<CertificateDer<'static>>,
    pub key: PrivateKeyDer<'static>,
    pub peers: Vec<CertificateDer<'static>>,
}

impl Identity {
    pub fn read(dir: &Path) -> Result<Self> {
        let certs = |file: &str| -> Result<_> {
            let chain =
                CertificateDer::pem_file_iter(dir.join(file))?.collect::<Result<Vec<_>, _>>()?;
            ensure!(!chain.is_empty(), "Missing certificates");
            Ok(chain)
        };
        let mut roots = RootCertStore::empty();
        for root in certs("ca.pem")? {
            roots.add(root)?;
        }
        Ok(Self {
            roots,
            chain: certs("tls.crt")?,
            key: PrivateKeyDer::from_pem_file(dir.join("tls.key"))
                .context("Missing private identity")?,
            peers: certs("peer.pem")?,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn verify_size_digest_and_basename() {
        let mut file = Blob {
            data: "AGFi".into(),
            size: 3,
            sha256: digest(b"\0ab"),
        };
        assert_eq!(file.verify().unwrap(), b"\0ab");
        file.size = 2;
        assert!(file.verify().is_err());
        file.size = 3;
        file.data = "AAAA".into();
        assert!(file.verify().is_err());
        assert!(filename("Grüße (2).txt"));
        for bad in [
            "../a.txt",
            "a/.b.csv",
            ".x.pdf",
            "a\nb.csv",
            "x.pdf.exe",
            "x\\y.txt",
            "x\u{202e}.txt",
        ] {
            assert!(!filename(bad));
        }
    }
}
