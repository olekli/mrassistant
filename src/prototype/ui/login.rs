//! The reader knows only the local profile name and public mirror binding.
//! Never evaluate a command line or address from a reconnection notice.
use super::*;
use anyhow::Context;
use serde::Deserialize;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Binding {
    profile: String,
    root: String,
}

impl Binding {
    pub(super) fn load(dir: &Path) -> Option<Self> {
        let marker = dir.join("gateway-reader");
        let meta = marker.symlink_metadata().ok()?;
        if !cfg!(feature = "desktop") || !meta.is_file() || meta.len() > 512 {
            return None;
        }
        let link: Self = serde_json::from_slice(&std::fs::read(marker).ok()?).ok()?;
        let hash = link.root.strip_prefix("gateway-")?;
        (hash.len() == 64
            && hash.bytes().all(|b| b.is_ascii_hexdigit())
            && (1..=48).contains(&link.profile.len())
            && link.profile.as_bytes()[0].is_ascii_alphanumeric()
            && link
                .profile
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"-_".contains(&b)))
        .then_some(link)
    }
}

impl App {
    pub(super) fn login_hint(&self, dir: &Path) -> Option<String> {
        let marker = dir.join("login-required");
        if self.login.is_some() {
            return marker
                .is_file()
                .then(|| "Sign in again · :login".to_owned());
        }
        std::fs::read_to_string(marker)
            .ok()
            .filter(|s| s.len() <= 1024)
            .map(|s| format!("Sign in · {}", clean(&s)))
    }

    pub(super) fn sign_in(&mut self) -> Result<()> {
        let link = self
            .login
            .as_ref()
            .context("Login requires a stored HTTPS profile")?;
        let mut prompt = Command::new(std::env::current_exe()?);
        prompt.args([
            "auth",
            "prompt",
            "--profile",
            &link.profile,
            "--binding",
            &link.root,
        ]);
        self.input = None;
        self.redraw = true;
        let status = run_terminal(&mut prompt)?;
        if status.code() == Some(130) {
            self.notice = "Login cancelled".into();
            return Ok(());
        }
        ensure!(
            status.success(),
            "Sign-in failed · check the saved profile and reopen the app"
        );
        // The native transport adopts the compatible new epoch on its next
        // tick. Require a fresh snapshot before allowing a new write.
        self.disconnected = true;
        self.reconnect = None;
        self.notice = "Signed in".into();
        self.notice_error = false;
        Ok(())
    }
}
