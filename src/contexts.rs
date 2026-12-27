use anyhow::{Context, Result, ensure};
use rustix::fs::{FlockOperation, flock};
use std::fs::{self, File};
use std::path::{Path, PathBuf};

pub struct Layout {
    pub root: PathBuf,
    pub maildir: PathBuf,
}

pub(crate) fn validate_id(id: &str) -> Result<()> {
    ensure!(
        !id.is_empty()
            && id.len() <= 64
            && id
                .bytes()
                .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'-' || c == b'_'),
        "use 1–64 lowercase letters, digits, hyphens or underscores for a context ID"
    );
    Ok(())
}

impl Layout {
    pub fn new(root: &Path) -> Result<Self> {
        fs::create_dir_all(root).with_context(|| format!("create {}", root.display()))?;
        let root = root.canonicalize()?;
        let contexts = root.join("contexts");
        let maildir = root.join("maildir");
        fs::create_dir_all(&contexts)?;
        for dir in ["cur", "new", "tmp"] {
            fs::create_dir_all(maildir.join("INBOX").join(dir))?;
        }
        Ok(Self { root, maildir })
    }

    pub fn lock_poller(&self) -> Result<File> {
        let file = File::options()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(self.root.join("poll.lock"))?;
        flock(&file, FlockOperation::NonBlockingLockExclusive)
            .context("cannot acquire poll.lock; check whether another poller is running")?;
        Ok(file)
    }
}
