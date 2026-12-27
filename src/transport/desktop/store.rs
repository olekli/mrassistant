//! The profile contains public endpoint and binding information only.
//! A unique epoch binds the keychain item and invalidates running transports.
use super::oauth::Endpoints;
use crate::protocol::{Metadata, origin};
use crate::reader::digest;
use anyhow::{Context, Result, bail, ensure};
use rustix::fs::{FlockOperation, flock};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::fs::{self, File};
use std::io::{Read, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use uuid::Uuid;

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Profile {
    pub version: u8,
    pub origin: String,
    pub meta: Metadata,
    pub endpoints: Endpoints,
    pub installation: String,
    pub subject: Uuid,
    pub epoch: Uuid,
    pub expires: u64,
    pub login_until: u64,
    pub signed_in: bool,
    pub rotating: bool,
}

impl Profile {
    pub fn active(&self) -> bool {
        self.signed_in && self.login_until > crate::protocol::now()
    }
    pub fn compatible(&self, other: &Self) -> bool {
        self.installation == other.installation
            && self.subject == other.subject
            && self.origin == other.origin
            && self.meta == other.meta
            && self.endpoints == other.endpoints
    }
    pub fn root(&self) -> String {
        let binding = format!(
            "{}\n{}\n{}",
            self.installation, self.meta.issuer, self.subject
        );
        format!("gateway-{:x}", Sha256::digest(binding.as_bytes()))
    }
    pub fn validate(&self) -> Result<()> {
        self.meta.validate()?;
        ensure!(
            origin(&self.origin)? == self.origin
                && self.version == 1
                && digest(&self.installation)
                && !self.subject.is_nil()
                && !self.epoch.is_nil(),
            "Invalid login profile"
        );
        self.endpoints.validate(&self.meta)
    }
    pub fn credential(&self) -> Vault {
        let id = format!(
            "{}\n{}\n{}\n{}\n{}",
            self.root(),
            self.meta.client_id,
            self.origin,
            self.endpoints.token_endpoint,
            self.epoch
        );
        Vault(format!("{:x}", Sha256::digest(id.as_bytes())))
    }
}

#[derive(Clone)]
pub struct Store {
    pub name: String,
    dir: PathBuf,
}
pub struct Lock {
    pub store: Store,
    _lock: File,
}

pub fn private(dir: &Path) -> Result<()> {
    let meta = dir.symlink_metadata()?;
    ensure!(
        meta.is_dir()
            && meta.uid() == rustix::process::geteuid().as_raw()
            && meta.mode() & 0o077 == 0,
        "Expected a private directory owned by this user (0700)"
    );
    Ok(())
}

impl Store {
    pub fn new(name: &str) -> Result<Self> {
        ensure!(
            (1..=48).contains(&name.len())
                && name.as_bytes()[0].is_ascii_alphanumeric()
                && name
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"-_".contains(&c)),
            "Invalid profile name"
        );
        let home = PathBuf::from(std::env::var_os("HOME").context("Missing HOME")?);
        ensure!(home.is_absolute(), "Use an absolute HOME");
        let dir = home.join(".config/mrassistant/gateway");
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&dir)?;
        private(&dir)?;
        Ok(Self {
            name: name.into(),
            dir,
        })
    }
    fn path(&self) -> PathBuf {
        self.dir.join(format!("{}.json", self.name))
    }

    /// The logical root stays stable when an existing mirror is adopted.
    /// Report the physical folder without treating an alias as a credential ID.
    pub fn file_folder(&self, profile: &Profile) -> Result<String> {
        let root = profile.root();
        let aliases = self.dir.join("roots");
        match aliases.symlink_metadata() {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(root),
            other => {
                other?;
            }
        }
        private(&aliases)?;
        let file = match File::options()
            .read(true)
            .custom_flags(
                (rustix::fs::OFlags::NOFOLLOW | rustix::fs::OFlags::NONBLOCK).bits() as i32,
            )
            .open(aliases.join(&root))
        {
            Ok(file) => file,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(root),
            Err(e) => return Err(e.into()),
        };
        let meta = file.metadata()?;
        ensure!(
            meta.is_file()
                && meta.nlink() == 1
                && meta.mode() & 0o077 == 0
                && meta.uid() == rustix::process::geteuid().as_raw()
                && (1..=180).contains(&meta.len()),
            "Unsafe file binding"
        );
        let mut alias = String::new();
        file.take(181).read_to_string(&mut alias)?;
        ensure!(
            alias.len() as u64 == meta.len()
                && alias
                    .bytes()
                    .enumerate()
                    .all(|(i, b)| b.is_ascii_alphanumeric()
                        || b == b'_'
                        || (i > 0 && b".@-".contains(&b))),
            "Invalid file binding"
        );
        Ok(alias)
    }

    pub fn read(&self) -> Result<Option<Profile>> {
        let path = self.path();
        let file = match File::options()
            .read(true)
            .custom_flags(rustix::fs::OFlags::NOFOLLOW.bits() as i32)
            .open(path)
        {
            Ok(f) => f,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(e.into()),
        };
        let meta = file.metadata()?;
        ensure!(
            meta.is_file()
                && meta.nlink() == 1
                && meta.mode() & 0o077 == 0
                && meta.len() <= 16384
                && meta.uid() == rustix::process::geteuid().as_raw(),
            "Unsafe profile"
        );
        let data: Profile = serde_json::from_reader(file.take(16385))
            .ok()
            .context("Malformed login profile")?;
        data.validate()?;
        Ok(Some(data))
    }
    fn lock_file(&self) -> Result<File> {
        let file = File::options()
            .write(true)
            .truncate(false)
            .create(true)
            .mode(0o600)
            .custom_flags(rustix::fs::OFlags::NOFOLLOW.bits() as i32)
            .open(self.dir.join(format!("{}.lock", self.name)))?;
        let meta = file.metadata()?;
        ensure!(
            meta.is_file()
                && meta.nlink() == 1
                && meta.mode() & 0o077 == 0
                && meta.uid() == rustix::process::geteuid().as_raw(),
            "Unsafe profile lock"
        );
        Ok(file)
    }
    // A rotating flag is only evidence of an interrupted token exchange if
    // nobody holds this profile's OS lock and the marker is still present.
    pub fn interrupted(&self) -> bool {
        let Ok(file) = self.lock_file() else {
            return true;
        };
        flock(&file, FlockOperation::NonBlockingLockExclusive).is_ok()
            && self.read().ok().flatten().is_some_and(|p| p.rotating)
    }
    pub async fn lock(&self) -> Result<Lock> {
        let file = self.lock_file()?;
        // Do not block a runtime thread or leave an uncancellable blocking task waiting.
        for _ in 0..400 {
            match flock(&file, FlockOperation::NonBlockingLockExclusive) {
                Ok(()) => {
                    return Ok(Lock {
                        store: self.clone(),
                        _lock: file,
                    });
                }
                Err(rustix::io::Errno::WOULDBLOCK) => {
                    tokio::time::sleep(std::time::Duration::from_millis(50)).await
                }
                Err(err) => return Err(err.into()),
            }
        }
        bail!("Another app is updating this login. Try again.")
    }
}

impl Lock {
    pub fn write(&self, data: &Profile) -> Result<()> {
        data.validate()?;
        let mut f = tempfile::NamedTempFile::new_in(&self.store.dir)?;
        serde_json::to_writer(&mut f, data)?;
        f.write_all(b"\n")?;
        f.as_file().sync_all()?;
        f.persist(self.store.path())?;
        File::open(&self.store.dir)?.sync_all()?;
        Ok(())
    }
}

const SERVICE: &str = "net.mrassistant.desktop";
const UNAVAILABLE: &str = "Cannot access secure storage. Unlock macOS Keychain or install secret-tool and unlock the Linux Secret Service. For a temporary session use mrassistant app --memory-only https://your-gateway.";
pub struct Vault(String);

#[cfg(target_os = "macos")]
impl Vault {
    pub async fn put(&self, value: &str) -> Result<()> {
        security_framework::passwords::set_generic_password(SERVICE, &self.0, value.as_bytes())
            .ok()
            .context(UNAVAILABLE)
    }
    pub async fn get(&self) -> Result<String> {
        let v = security_framework::passwords::get_generic_password(SERVICE, &self.0)
            .ok()
            .context(UNAVAILABLE)?;
        String::from_utf8(v).ok().context(UNAVAILABLE)
    }
    pub async fn clear(&self) -> Result<()> {
        security_framework::passwords::delete_generic_password(SERVICE, &self.0)
            .ok()
            .context(UNAVAILABLE)
    }
}

#[cfg(not(target_os = "macos"))]
impl Vault {
    async fn run(&self, op: &str, item: Option<&str>) -> Result<Vec<u8>> {
        use std::process::Stdio;
        use tokio::{
            io::{AsyncReadExt, AsyncWriteExt},
            process::Command,
        };
        let mut command = Command::new("/usr/bin/secret-tool");
        command.arg(op);
        if item.is_some() {
            command.arg("--label=mrassistant desktop refresh");
        }
        let mut child = command
            .kill_on_drop(true)
            .args(["service", SERVICE, "binding", &self.0])
            .stdin(Stdio::piped())
            .stderr(Stdio::null())
            .stdout(Stdio::piped())
            .spawn()
            .ok()
            .context(UNAVAILABLE)?;
        let io = async {
            let mut stdin = child.stdin.take().context(UNAVAILABLE)?;
            if let Some(value) = item {
                stdin
                    .write_all(value.as_bytes())
                    .await
                    .ok()
                    .context(UNAVAILABLE)?;
            }
            drop(stdin);
            let mut response = Vec::new();
            child
                .stdout
                .take()
                .context(UNAVAILABLE)?
                .take(16385)
                .read_to_end(&mut response)
                .await
                .ok()
                .context(UNAVAILABLE)?;
            ensure!(
                response.len() <= 16384 && child.wait().await.ok().is_some_and(|s| s.success()),
                UNAVAILABLE
            );
            Ok(response)
        };
        tokio::time::timeout(std::time::Duration::from_secs(12), io)
            .await
            .ok()
            .context(UNAVAILABLE)?
    }
    pub async fn put(&self, value: &str) -> Result<()> {
        self.run("store", Some(value)).await.map(|_| ())
    }
    pub async fn get(&self) -> Result<String> {
        let v = String::from_utf8(self.run("lookup", None).await?)
            .ok()
            .context(UNAVAILABLE)?;
        ensure!(!v.trim().is_empty(), UNAVAILABLE);
        Ok(v.trim_end().into())
    }
    pub async fn clear(&self) -> Result<()> {
        self.run("clear", None).await.map(|_| ())
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn profile_is_a_leaf() {
        for name in ["/tmp/a", "../a", "-a", "a/b", "a\n", ""] {
            assert!(super::Store::new(name).is_err());
        }
    }

    #[cfg(target_os = "macos")]
    #[tokio::test]
    #[ignore = "Use an unlocked, disposable macOS Keychain"]
    async fn native_keychain_rotation() -> anyhow::Result<()> {
        let item = super::Vault(format!("integration-test-{}", uuid::Uuid::new_v4()));
        let first = uuid::Uuid::new_v4().to_string();
        let second = uuid::Uuid::new_v4().to_string();
        let result = async {
            item.put(&first).await?;
            anyhow::ensure!(item.get().await? == first, "Keychain read failed");
            item.put(&second).await?;
            anyhow::ensure!(item.get().await? == second, "Keychain rotation failed");
            Ok::<_, anyhow::Error>(())
        }
        .await;
        let cleared = item.clear().await;
        result?;
        cleared?;
        anyhow::ensure!(item.get().await.is_err(), "Keychain cleanup failed");
        Ok(())
    }
}
