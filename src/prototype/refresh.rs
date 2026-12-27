//! Keep live refreshes small over SSH. The server still builds one complete
//! database snapshot. It can refer to an identical row in the reader's last
//! snapshot by position. No session state or private mail cache on the server.
use super::{Request, Snapshot, call};
use anyhow::{Context, Result, ensure};
use base64::{Engine, engine::general_purpose::STANDARD_NO_PAD};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::path::Path;

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Known {
    messages: Vec<String>,
    ledger: String,
}

// Include all visible fields. For example, a new thread summary does not
// change any message's review revision. A Message-ID alone is insufficient.
fn tag(value: &impl Serialize) -> Result<String> {
    let hash = Sha256::digest(serde_json::to_vec(value)?);
    Ok(STANDARD_NO_PAD.encode(&hash[..16]))
}

impl Known {
    fn new(snapshot: &Snapshot) -> Result<Self> {
        Ok(Self {
            messages: snapshot.messages.iter().map(tag).collect::<Result<_>>()?,
            ledger: tag(&snapshot.ledger)?,
        })
    }

    #[cfg(any(feature = "prototype-server", test))]
    pub(super) fn encode(&self, snapshot: &Snapshot) -> Result<Value> {
        let indexes: std::collections::HashMap<_, _> = self
            .messages
            .iter()
            .enumerate()
            .map(|(i, hash)| (hash, i))
            .collect();
        let mut result = serde_json::to_value(snapshot)?;
        for (i, row) in snapshot.messages.iter().enumerate() {
            if let Some(position) = indexes.get(&tag(row)?) {
                result["messages"][i] = Value::from(*position);
            }
        }
        if self.ledger == tag(&snapshot.ledger)? {
            result["ledger"] = Value::Null;
        }
        Ok(result)
    }
}

pub(super) fn decode(mut data: Value, previous: &Snapshot) -> Result<Snapshot> {
    // Restore in server order. A deleted, ignored or off-page row is never
    // retained by default. This also handles a completely empty result.
    let rows = data["messages"].as_array_mut().context("Missing mail")?;
    for row in rows {
        if let Some(index) = row.as_u64() {
            let item = previous
                .messages
                .get(usize::try_from(index)?)
                .context("Invalid mail reference")?;
            *row = serde_json::to_value(item)?;
        }
    }
    if data.get("ledger").is_some_and(Value::is_null) {
        data["ledger"] = serde_json::to_value(&previous.ledger)?;
    }
    let mut snapshot: Snapshot = serde_json::from_value(data)?;
    ensure!(snapshot.page.is_some(), "Invalid archive page");
    // Keep the reader's local order, including for asynchronous Spotlight
    // results. The caller checks all policy names and strict flags by position.
    snapshot.policies.sort_by_key(|p| {
        previous
            .policies
            .iter()
            .position(|old| old.name == p.name)
            .unwrap_or(usize::MAX)
    });
    Ok(snapshot)
}

// The picker keeps the previous snapshot pinned while a worker performs
// the socket call. Only the compact request has to move to that worker.
pub(super) fn page_request(
    previous: &Snapshot,
    offset: usize,
    query: String,
    context: Option<&str>,
) -> Result<Request> {
    let known = previous
        .page
        .as_ref()
        .filter(|page| page.compact)
        .map(|_| Known::new(previous))
        .transpose()?;
    Ok(Request::Archive {
        offset,
        query,
        context: context
            .filter(|_| previous.page.as_ref().is_some_and(|p| p.context_filter))
            .map(str::to_owned),
        known,
    })
}

pub(super) fn page(
    dir: &Path,
    previous: &Snapshot,
    offset: usize,
    query: String,
    context: Option<&str>,
) -> Result<Snapshot> {
    let request = page_request(previous, offset, query, context)?;
    let result = call(dir, request)?;
    let state = decode(result, previous)?;
    if previous.page.as_ref().is_some_and(|p| p.context_filter) {
        ensure!(
            state.page.as_ref().and_then(|p| p.context.as_deref()) == context,
            "Wrong mail context"
        );
    }
    Ok(state)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn fixture() -> Snapshot {
        let messages: Vec<_> = (0..5)
            .map(|i| {
                json!({
                    "id":format!("m{i}"),"fingerprint":format!("f{i}"),"from":"Oak","to":"Alex",
                    "cc":"","subject":"Delivery","date":"Friday","timestamp":i,"summary":"Sent",
                    "seen":false,"thread":"oak","route":"thread","reviewed":false,"revision":1,
                    "contexts":["prints"],"reviewed_contexts":[],"triage_contexts":["prints"],
                    "ignored":false
                })
            })
            .collect();
        serde_json::from_value(json!({
            "messages":messages,"page":{"compact":true},"todos":[],"projects":[],
            "status":{"pending":0,"held":0,"updates":0,"automatic":false}
        }))
        .unwrap()
    }

    #[test]
    fn refresh_tracks_reordering_removal_and_new_analysis_without_a_revision_change() -> Result<()>
    {
        let prior = fixture();
        let known = Known::new(&prior)?;
        let mut state = fixture();
        state.messages.remove(1);
        state.messages.reverse();
        state.messages[0].mail.seen = true;
        state.messages[1]
            .thread_summaries
            .insert("prints".into(), "Arrived".into());
        state.messages[2].mail.summary = "Changed".into();
        let wire = known.encode(&state)?;
        assert_eq!(wire["messages"][3], 0);
        assert!(wire["ledger"].is_null());
        for i in 0..3 {
            assert!(wire["messages"][i].is_object());
        }
        assert_eq!(serde_json::to_value(decode(wire, &prior)?)?, json!(state));
        state.messages.clear();
        state.ledger.orders.push(Default::default());
        let wire = known.encode(&state)?;
        assert!(wire["ledger"].is_object());
        assert_eq!(serde_json::to_value(decode(wire, &prior)?)?, json!(state));
        Ok(())
    }

    #[test]
    fn complete_response_and_invalid_reference() -> Result<()> {
        let prior = fixture();
        assert_eq!(json!(decode(json!(prior), &prior)?), json!(prior));
        let mut data = Known::new(&prior)?.encode(&prior)?;
        assert_eq!(data["messages"], json!([0, 1, 2, 3, 4]));
        data["messages"][0] = json!(33);
        assert!(decode(data, &prior).is_err());
        Ok(())
    }
}
