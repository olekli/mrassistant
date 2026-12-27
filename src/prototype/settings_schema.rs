//! Constraints shared by the reader's YAML files and the state service.
//! The service also validates the complete settings against its live catalog.
use anyhow::{Result, ensure};

pub(super) const MAX_BYTES: usize = 2 * 1024 * 1024;
pub(super) const MAX_CONTEXTS: usize = 31;

pub(super) fn valid_id(name: &str) -> bool {
    name.len() <= 32
        && name.starts_with(|c: char| c.is_ascii_lowercase())
        && crate::contexts::validate_id(name).is_ok()
}

pub(super) fn valid_description(text: &str) -> bool {
    !text.trim().is_empty() && text.chars().count() <= 8000 && !text.contains('\0')
}

pub(super) fn check_field(section: &str, field: &str) -> Result<()> {
    ensure!(
        matches!(
            (section, field),
            (
                "mail",
                "address"
                    | "imap_host"
                    | "imap_port"
                    | "smtp_host"
                    | "smtp_port"
                    | "always_bcc"
                    | "email_me_authserv_id"
            ) | ("calendar", "username" | "collection_url")
                | ("mail" | "calendar", "credential_ref")
        ),
        "Unknown account field. Never enter passwords or tokens"
    );
    Ok(())
}
