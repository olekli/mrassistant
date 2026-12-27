//! Payloads are compiled into both the reader and its narrower network contract.
//! Keep serde attributes identical so retries keep their original command digest.
use serde::{Deserialize, Serialize};
use uuid::Uuid;

// Only the trusted client can acknowledge delivery. It supplies the two
// components that vary locally, never a free-form path or an OS error.
#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AttachmentDestination {
    pub(crate) host: String,
    pub(crate) copy: u16,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AttachmentFailure {
    Storage,
    Permissions,
    NoSpace,
    Conflict,
    Integrity,
    Transfer,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DraftEdit {
    pub(crate) request_id: Uuid,
    pub(crate) id: Uuid,
    pub(crate) revision: i64,
    pub(crate) action: String,
    pub(crate) body: Option<String>,
    // For sends echo exactly the recipients shown for this revision.
    // Omit empty legacy fields so saved command receipts remain replayable.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) cc: Option<Vec<String>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) bcc: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ContactStyle {
    pub(crate) salutation: String,
    pub(crate) formality: String,
    pub(crate) closing: String,
    pub(crate) signature: String,
}

// Only the reader can confirm preferences. Bind confirmation to both the
// displayed draft revision and the previous preference version (if any).
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ContactEdit {
    pub(crate) request_id: Uuid,
    pub(crate) context: String,
    pub(crate) id: Uuid,
    pub(crate) revision: i64,
    pub(crate) version: Option<Uuid>,
    pub(crate) style: Option<ContactStyle>,
}

// Notes describe a relationship in one context. A change of From does
// not create a new relationship or alter either sender's saved greeting.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RecipientNotesEdit {
    pub(crate) request_id: Uuid,
    pub(crate) context: String,
    pub(crate) recipient: String,
    pub(crate) version: Option<Uuid>,
    pub(crate) proposal_version: Option<Uuid>,
    pub(crate) text: String,
}

#[derive(Debug, Serialize, Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Review {
    pub(crate) request_id: Uuid,
    pub(crate) message_id: String,
    pub(crate) revision: i64,
    pub(crate) line: String,
    // Keep the original command digest on retries across the schema upgrade.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) context: Option<String>,
}

#[derive(Debug, Serialize, Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Edit {
    pub(crate) request_id: Uuid,
    pub(crate) key: String,
    pub(crate) revision: i64,
    pub(crate) line: String,
}
