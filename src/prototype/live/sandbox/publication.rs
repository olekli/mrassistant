//! Only the reader can approve an export. Work pulls approved bytes on a
//! dedicated socket. These operations are never part of the session API.
use super::super::super::{read_frame, send};
use super::*;
use std::os::unix::fs::{DirBuilderExt, FileTypeExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::time::{SystemTime, UNIX_EPOCH};

const TTL: u64 = 900;

pub(super) struct Export {
    pub id: Uuid,
    pub context: String,
    revision: String,
    name: String,
    size: usize,
    sha256: String,
    blob: Option<Arc<wire::Blob>>,
    created: Instant,
    expires_at: u64,
    status: &'static str,
    claim: Option<Instant>,
    published: Option<String>,
}

impl Export {
    pub fn pending(&self) -> bool {
        self.blob.is_some()
    }
    fn finish(&mut self, state: &'static str) {
        self.status = state;
        self.blob = None;
    }
    fn check(&mut self, access: &Access) {
        if self.pending()
            && (self.revision != access.revision
                || !access.config.exports
                || self.created.elapsed().as_secs() >= TTL)
        {
            self.finish(if self.claim.is_some() {
                "unknown"
            } else {
                "expired"
            });
        }
    }
    pub fn summary(&self) -> Value {
        let mut item = json!({"id":self.id,"filename":self.name,"size":self.size,"sha256":self.sha256,
            "expires_at":self.expires_at,"status":self.status});
        if let Some(name) = &self.published {
            item["published_filename"] = json!(name);
            item["delivery"] = json!("Published to the mirror. No local save acknowledgement.");
        }
        item
    }
}

impl Book {
    pub(super) fn export_count(&self) -> usize {
        self.exports.iter().filter(|e| e.pending()).count()
            + self
                .leases
                .values()
                .flat_map(|l| &l.history)
                .filter(|r| r.kind == "export" && r.pending())
                .count()
    }
    pub(super) fn capture(
        &mut self,
        id: Uuid,
        context: String,
        revision: String,
        name: String,
        blob: wire::Blob,
    ) {
        if self.exports.len() >= HISTORY
            && let Some(n) = self.exports.iter().position(|e| !e.pending())
        {
            self.exports.remove(n);
        }
        self.exports.push_back(Export {
            id,
            context,
            revision,
            name,
            size: blob.size,
            sha256: blob.sha256.clone(),
            blob: Some(Arc::new(blob)),
            created: Instant::now(),
            expires_at: SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap_or_default()
                .as_secs()
                + TTL,
            status: "pending_review",
            claim: None,
            published: None,
        });
    }
    pub(super) fn expire_exports(&mut self, context: &str, access: &Access) {
        for item in self.exports.iter_mut().filter(|e| e.context == context) {
            item.check(access)
        }
        self.exports
            .retain(|e| e.created.elapsed().as_secs() < wire::LIFETIME);
    }
    fn decide(
        &mut self,
        context: &str,
        access: &Access,
        id: Uuid,
        sha256: &str,
        publish: bool,
    ) -> Result<Value> {
        let available = self.can_publish();
        let item = self
            .exports
            .iter_mut()
            .find(|e| {
                e.context == context
                    && e.id == id
                    && e.sha256 == sha256
                    && e.revision == access.revision
            })
            .context("Export changed or expired. Refresh the review.")?;
        item.check(access);
        match (item.status, publish) {
            ("pending_review", true) => {
                ensure!(available, "Publisher unavailable. Try again later.");
                item.status = "publishing";
            }
            ("pending_review", false) => item.finish("discarded"),
            ("publishing" | "published" | "failed" | "unknown", true) | ("discarded", false) => {}
            _ => bail!("Review has already ended. Refresh the list."),
        }
        Ok(item.summary())
    }
}

impl Sandbox {
    pub fn exports(&self, context: &str) -> Result<Value> {
        let core = self.core()?;
        let access = core.checked(context)?;
        ensure!(access.config.exports, "Export review disabled");
        let mut book = core.lock()?;
        book.expire_exports(context, &access);
        let items: Vec<_> = book
            .exports
            .iter()
            .rev()
            .filter(|e| e.context == context && e.revision == access.revision)
            .take(32)
            .map(Export::summary)
            .collect();
        Ok(json!({"items":items,"publisher":book.can_publish()}))
    }

    pub fn review(&self, context: &str, id: Uuid, sha256: &str, publish: bool) -> Result<Value> {
        let core = self.core()?;
        let access = core.checked(context)?;
        ensure!(access.config.exports, "Export review disabled");
        core.lock()?.decide(context, &access, id, sha256, publish)
    }
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Call {
    Transfers {},
    TransferReady {
        context: String,
        workspace: Uuid,
        revision: i64,
    },
    Usage {
        since: i64,
        context: String,
        model: String,
    },
    Claim {},
    Ack {
        id: Uuid,
        sha256: String,
        copy: Option<u16>,
        receipt: Option<Uuid>,
    },
}

fn numbered(name: &str, copy: u16) -> Result<String> {
    ensure!((1..=9999).contains(&copy), "Invalid publication receipt");
    if copy == 1 {
        return Ok(name.to_owned());
    }
    let (stem, ext) = name.rsplit_once('.').context("Missing extension")?;
    Ok(format!("{stem} ({copy}).{ext}"))
}

impl Core {
    fn publication(&self, call: Call) -> Result<Value> {
        match call {
            Call::Ack {
                receipt: Some(_), ..
            }
            | Call::Transfers {}
            | Call::TransferReady { .. }
            | Call::Usage { .. } => bail!(DENIED),
            Call::Claim {} => {
                let target = {
                    let mut book = self.lock()?;
                    book.publisher = Some(Instant::now());
                    book.exports
                        .iter()
                        .find(|e| {
                            e.status == "publishing"
                                && e.claim.is_none_or(|t| t.elapsed().as_secs() >= 12)
                        })
                        .map(|e| (e.context.clone(), e.id))
                };
                let Some((context, id)) = target else {
                    return Ok(Value::Null);
                };
                let access = self.checked(&context)?;
                let (name, blob) = {
                    let mut book = self.lock()?;
                    let item = book
                        .exports
                        .iter_mut()
                        .find(|item| item.id == id)
                        .context(DENIED)?;
                    item.check(&access);
                    ensure!(item.status == "publishing", DENIED);
                    item.claim = Some(Instant::now());
                    (item.name.clone(), item.blob.clone().context(DENIED)?)
                };
                // Do not hold the book lock while copying a large payload.
                Ok(
                    json!({"id":id,"context":context,"filename":name,"size":blob.size,"sha256":blob.sha256,"data":blob.data}),
                )
            }
            Call::Ack {
                id,
                sha256,
                copy,
                receipt: None,
            } => {
                let mut book = self.lock()?;
                let item = book
                    .exports
                    .iter_mut()
                    .find(|item| item.id == id && item.sha256 == sha256 && item.claim.is_some())
                    .context(DENIED)?;
                if item.status == "publishing" {
                    if let Some(copy) = copy {
                        item.published = Some(numbered(&item.name, copy)?);
                        item.finish("published");
                    } else {
                        item.finish("failed");
                    }
                }
                Ok(json!({"status":item.status}))
            }
        }
    }
}

fn handle(
    core: Option<&Core>,
    sessions: &super::super::super::sessions::Sessions,
    pool: &db::Pool,
    mut stream: UnixStream,
) -> Result<()> {
    stream.set_read_timeout(Some(Duration::from_secs(3)))?;
    stream.set_write_timeout(Some(Duration::from_secs(8)))?;
    let request = serde_json::from_slice::<Call>(&read_frame(&stream)?)?;
    let result = match request {
        Call::Transfers {} => sessions.transfers(&mut *pool.get()?)?,
        Call::TransferReady {
            context,
            workspace,
            revision,
        } => sessions.transfer_ready(&mut *pool.get()?, &context, workspace, revision)?,
        Call::Usage {
            since,
            context,
            model,
        } => sessions.usage_report(&mut *pool.get()?, since, &context, &model)?,
        Call::Claim {} => {
            let legacy = core
                .map(|c| c.publication(Call::Claim {}))
                .transpose()?
                .unwrap_or(Value::Null);
            if legacy.is_null() && sessions.enabled() {
                sessions.claim_export(&mut *pool.get()?)?
            } else {
                legacy
            }
        }
        Call::Ack {
            id,
            sha256,
            copy,
            receipt,
        } => {
            if let Some(c) = core
                && c.lock()?.exports.iter().any(|e| e.id == id)
            {
                c.publication(Call::Ack {
                    id,
                    sha256,
                    copy,
                    receipt,
                })?
            } else {
                ensure!(sessions.enabled(), DENIED);
                sessions.ack_export(&mut *pool.get()?, id, &sha256, copy, receipt)?
            }
        }
    };
    send(&mut stream, &result)
}

pub(super) fn start(
    root: &Path,
    core: Option<Arc<Core>>,
    sessions: super::super::super::sessions::Sessions,
    pool: db::Pool,
) -> Result<()> {
    let dir = root.join("publisher");
    if !dir.exists() {
        fs::DirBuilder::new().mode(0o700).create(&dir)?;
    }
    let meta = dir.symlink_metadata()?;
    ensure!(
        meta.is_dir() && meta.permissions().mode() & 0o077 == 0,
        "Publisher directory must be private"
    );
    let path = dir.join("exports.sock");
    if let Ok(meta) = path.symlink_metadata() {
        ensure!(meta.file_type().is_socket(), "Unexpected publisher path");
        fs::remove_file(&path)?;
    }
    let listener = UnixListener::bind(&path)?;
    fs::set_permissions(&path, fs::Permissions::from_mode(0o600))?;
    thread::spawn(move || {
        for stream in listener.incoming().flatten() {
            let _ = handle(core.as_deref(), &sessions, &pool, stream);
        }
    });
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn exact_authority_and_immutable_review() {
        let mut b = Book {
            exports_enabled: true,
            publisher: Some(Instant::now()),
            ..Default::default()
        };
        let access = Access {
            revision: "a".into(),
            config: Config {
                enabled: true,
                contexts: Default::default(),
                exports: true,
                reusable: true,
                idle: 30,
                life: 100,
                max: 1,
            },
        };
        let id = Uuid::new_v4();
        let blob = wire::Blob {
            sha256: wire::digest(b"x"),
            size: 1,
            data: "eA==".into(),
        };
        let hash = blob.sha256.clone();
        b.capture(id, "first".into(), "a".into(), "a.csv".into(), blob.clone());
        assert!(b.decide("other", &access, id, &hash, true).is_err());
        assert!(b.decide("first", &access, id, "imposter", true).is_err());
        assert_eq!(b.exports[0].status, "pending_review");
        for _ in 0..2 {
            let item = b.decide("first", &access, id, &hash, true).unwrap();
            assert!(item.get("data").is_none());
            assert_eq!(item["status"], "publishing");
        }
        assert!(b.decide("first", &access, id, &hash, false).is_err());
        b.exports[0].created -= Duration::from_secs(TTL);
        b.expire_exports("first", &access);
        assert!(b.exports[0].blob.is_none());
        let next = Uuid::new_v4();
        b.capture(next, "first".into(), "a".into(), "b.csv".into(), blob);
        assert_eq!(
            b.decide("first", &access, next, &hash, false).unwrap()["status"],
            "discarded"
        );
        assert!(b.exports[1].blob.is_none());
        assert!(b.decide("first", &access, next, &hash, true).is_err());
    }
}
