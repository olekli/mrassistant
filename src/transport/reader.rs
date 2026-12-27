//! External v1 only permits typed reader operations. Deserializing the private
//! Request enum directly would expose ingestion, provider and operator paths.
use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

#[path = "payloads.rs"]
mod payloads;
use payloads::*;

pub const FRAME: usize = 16 * 1024 * 1024;
pub const VERSION: u8 = 7;

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Call {
    pub version: u8,
    pub request: Reader,
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Known {
    messages: Vec<String>,
    ledger: String,
}

#[derive(Debug, Serialize, Deserialize, Default)]
#[serde(deny_unknown_fields, default)]
pub struct PlanEdit {
    pub request_id: Uuid,
    pub key: String,
    pub revision: i64,  // expected task revision
    pub action: String, // window, clear, block, move, remove
    pub window: Option<Window>,
    pub event: Option<Event>, // block, move, remove (id + revision for existing)
}

#[derive(Debug, Serialize, Deserialize, Default)]
#[serde(deny_unknown_fields, default)]
pub struct Window {
    pub mode: String, // only, prefer, once
    pub names: Vec<String>,
    pub from: Option<String>,
    pub until: Option<String>,
    pub minutes: i64,
}

#[derive(Debug, Serialize, Deserialize, Default)]
#[serde(deny_unknown_fields, default)]
pub struct Event {
    pub id: String,
    pub title: String,
    pub calendar: String,
    pub start: String,
    pub end: String,
    pub location: String,
    pub kind: String, // busy, free, window, blocked, block
    pub task: Option<String>,
    pub travel: i64,
    pub all_day: bool,
    pub recurring: bool,
    pub revision: i64,
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum Session {
    Retry {
        context: String,
    },
    Open {
        context: String,
        provider: String,
        takeover: Option<Uuid>,
        switch_from: Option<Uuid>,
        #[serde(skip_serializing_if = "Option::is_none")]
        resume: Option<Uuid>,
    },
    Inspect {
        context: String,
    },
    Stop {
        context: String,
        lease: Uuid,
    },
    Review {
        context: String,
        id: Uuid,
        sha256: String,
        approve: bool,
    },
    Reviews {
        context: String,
    },
    Detail {
        context: String,
        id: Uuid,
    },
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum Reader {
    List {},
    Archive {
        offset: usize,
        query: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        context: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        known: Option<Known>,
    },
    Bodies {
        ids: Vec<String>,
        #[serde(default, skip_serializing_if = "std::ops::Not::not")]
        details: bool,
    },
    Changes {},
    SessionControl {
        operation: Session,
    },
    AttachmentDownloads {},
    AttachmentFetch {
        id: Uuid,
    },
    AttachmentReceived {
        id: Uuid,
        sha256: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        destination: Option<AttachmentDestination>,
    },
    AttachmentFailed {
        id: Uuid,
        reason: AttachmentFailure,
    },
    SlackPosts {
        id: String,
        revision: i64,
    },
    GetSettings {},
    SaveSettings {
        revision: i64,
        config: String,
    },
    IgnoredSenders {},
    AllowSender {
        address: String,
        request_id: Uuid,
    },
    RefreshCalendar {},
    SessionProject {
        request_id: Uuid,
        context: String,
        name: String,
    },
    Capabilities {},
    Planning(Box<PlanEdit>),
    Review(Review),
    Draft(DraftEdit),
    Contact {
        context: String,
        id: Uuid,
        revision: i64,
    },
    ContactEdit(ContactEdit),
    RecipientNotes {
        context: String,
        recipient: String,
    },
    SaveRecipientNotes(RecipientNotesEdit),
    RejectRecipientNotes {
        request_id: Uuid,
        context: String,
        recipient: String,
        proposal_version: Uuid,
    },
    RecipientDirectory {
        context: String,
    },
    AttachDrafts {
        context: String,
    },
    Outbox {
        context: String,
    },
    Edit(Edit),
    Update {
        context: Option<String>,
    },
    Status {},
    SyncDetails {},
    Usage {
        since: String,
    },
}

impl Call {
    pub fn parse(raw: &[u8]) -> Result<Self> {
        ensure!(raw.len() < FRAME, "reader frame too large");
        // Parse straight into typed structures, including nested operations.
        // An intermediate serde_json::Value would silently collapse duplicate keys.
        let call: Self = serde_json::from_slice(raw)?;
        ensure!(call.version == VERSION, "unsupported reader version");
        match &call.request {
            Reader::SessionControl { operation } => {
                ensure!(raw.len() <= 16_384, "large control request");
                operation.validate()?;
            }
            Reader::Draft(draft) => ensure!(
                matches!(
                    draft.action.as_str(),
                    "edit" | "discard" | "retry" | "from" | "task" | "cc" | "send"
                ),
                "unsupported draft action"
            ),
            Reader::Planning(edit) => ensure!(
                matches!(
                    edit.action.as_str(),
                    "window" | "clear" | "block" | "move" | "remove"
                ),
                "unsupported planning action"
            ),
            _ => {}
        }
        Ok(call)
    }

    pub fn session(&self) -> bool {
        matches!(self.request, Reader::SessionControl { .. })
    }

    pub fn opens(&self) -> bool {
        matches!(
            self.request,
            Reader::SessionControl {
                operation: Session::Open { .. }
            }
        )
    }

    pub fn timeout(&self) -> u64 {
        match self.request {
            Reader::List {} | Reader::Archive { .. } | Reader::Bodies { .. } => 20,
            _ => 6,
        }
    }

    pub fn frame(&self) -> Result<Vec<u8>> {
        let mut buf = serde_json::to_vec(self)?;
        buf.push(b'\n');
        ensure!(buf.len() <= FRAME, "reader frame too large");
        Ok(buf)
    }
}

pub fn context(name: &str) -> bool {
    (1..=32).contains(&name.len())
        && name.as_bytes()[0].is_ascii_lowercase()
        && name
            .bytes()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'-' || c == b'_')
}

pub fn digest(text: &str) -> bool {
    text.len() == 64
        && text
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

impl Session {
    fn validate(&self) -> Result<()> {
        let name = match self {
            Self::Open {
                context,
                provider,
                takeover,
                switch_from,
                resume,
            } => {
                ensure!(
                    resume.is_none_or(|id| !id.is_nil()
                        && takeover.is_none()
                        && switch_from.is_none()),
                    "resuming a session cannot change provider or take over a connection"
                );
                ensure!(
                    matches!(provider.as_str(), "codex" | "vibe"),
                    "unknown provider"
                );
                context
            }
            Self::Review {
                context, sha256, ..
            } => {
                ensure!(digest(sha256), "invalid review hash");
                context
            }
            Self::Retry { context }
            | Self::Inspect { context }
            | Self::Stop { context, .. }
            | Self::Reviews { context }
            | Self::Detail { context, .. } => context,
        };
        ensure!(context(name), "invalid context");
        Ok(())
    }
}

/// Public, stable installation identity, independent of host names and TLS rotation.
/// The private marker itself stays off the wire.
pub fn installation(marker: Uuid) -> String {
    use sha2::{Digest, Sha256};
    let mut hash = Sha256::new();
    hash.update(b"mrassistant/installation/v1\0");
    hash.update(marker.as_bytes());
    format!("{:x}", hash.finalize())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rejects_machine_requests_and_ambiguous_frames() {
        for request in [
            r#"{"op":"route","id":"a","from":"x","fingerprint":"","siblings":[]}"#,
            r#"{"op":"list","typo":1}"#,
            r#"{"op":"ingest"}"#,
            r#"{"op":"sync","discard_create_receipt":false}"#,
            r#"{"op":"sample_history"}"#,
            r#"{"op":"calendar_samples"}"#,
            r#"{"op":"sandbox_exports","context":"x"}"#,
            r#"{"op":"session_control","operation":{"op":"manager","context":"x"}}"#,
            r#"{"op":"session_control","operation":{"op":"open","context":"x","provider":"y"}}"#,
            r#"{"op":"session_control","operation":{"op":"open","context":"x","provider":"vibe","pod":1}}"#,
            r#"{"op":"session_control","operation":{"op":"inspect","context":"x","context":"y"}}"#,
            r#"{"op":"list","op":"status"}"#,
        ] {
            let frame = format!(r#"{{"version":7,"request":{request}}}"#);
            assert!(Call::parse(frame.as_bytes()).is_err(), "{request}");
        }
        assert!(Call::parse(br#"{"version":6,"request":{"op":"list"}}"#).is_err());
    }
}
