//! The session can select a MIME part, but only the trusted reader can fetch
//! its bytes. Keep bounded receipts in memory without storing the files.
use super::super::{AttachmentDestination, AttachmentFailure};
use super::{reader::original, *};
use std::collections::HashSet;
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Instant;

#[derive(Deserialize)]
#[serde(deny_unknown_fields, rename_all = "snake_case")]
#[allow(
    clippy::enum_variant_names,
    reason = "Variant names serialize to the public tool protocol"
)]
enum Tool {
    MailDownloadStatus {
        download_ids: Option<Vec<Uuid>>,
    },
    MailAttachments {
        message_id: String,
    },
    MailAttachmentRead {
        message_id: String,
        attachment_id: String,
        offset: Option<u32>,
    },
    MailDownloadAttachment {
        message_id: String,
        attachment_id: String,
    },
}

#[derive(Clone)]
enum Delivery {
    Pending(Option<AttachmentFailure>),
    Saved(Option<String>),
}

#[derive(Clone)]
struct Download {
    id: Uuid,
    created: Instant,
    context: String,
    message_id: String,
    attachment_id: String,
    filename: String,
    sha256: String,
    delivery: Delivery,
}

const EXPIRES: Duration = Duration::from_secs(3600);
const HISTORY: Duration = Duration::from_secs(24 * 3600);
const BATCH: usize = 64;
const CAPACITY: usize = 256;

impl Download {
    fn active(&self) -> bool {
        matches!(self.delivery, Delivery::Pending(_)) && self.created.elapsed() < EXPIRES
    }

    fn destination(&self, dest: &AttachmentDestination) -> Result<String> {
        // This is the client's percent-encoded SSH alias. No absolute path,
        // local username or caller-supplied filename is accepted.
        ensure!(
            !matches!(dest.host.as_str(), "" | "." | "..")
                && dest.host.len() <= 180
                && dest
                    .host
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"@-_.~%".contains(&c))
                && (1..=9999).contains(&dest.copy),
            "Invalid download destination"
        );
        let name = match (dest.copy, self.filename.rsplit_once('.')) {
            (1, _) => self.filename.clone(),
            (n, Some((stem, ext))) => format!("{stem} ({n}).{ext}"),
            (n, None) => format!("{} ({n})", self.filename),
        };
        Ok(format!(
            "~/mrassistant-artifacts/{}/{}/files/attachments/{name}",
            dest.host, self.context
        ))
    }

    fn status(&self) -> Value {
        let mut item = json!({"download_id":self.id,"message_id":self.message_id,
            "attachment_id":self.attachment_id,"filename":self.filename});
        match &self.delivery {
            Delivery::Saved(path) => {
                item["status"] = json!("saved");
                // Older clients acknowledge a verified checksum but cannot
                // report the actual location.
                item["destination"] = json!(path);
            }
            Delivery::Pending(_) if !self.active() => item["status"] = json!("expired"),
            Delivery::Pending(None) => item["status"] = json!("queued"),
            Delivery::Pending(Some(failure)) => {
                item["status"] = json!("failed");
                item["retrying"] = json!(true);
                item["reason"] = json!(match failure {
                    AttachmentFailure::Storage => "The client could not write the file",
                    AttachmentFailure::Permissions =>
                        "The client lacks permission to save the file",
                    AttachmentFailure::NoSpace => "Insufficient disk space on the client",
                    AttachmentFailure::Conflict => "No safe filename was available",
                    AttachmentFailure::Integrity => "File verification failed",
                    AttachmentFailure::Transfer => "Attachment transfer failed",
                });
            }
        }
        item
    }
}

#[derive(Clone, Default)]
pub(in super::super) struct Downloads(Arc<Mutex<Vec<Download>>>);

impl Downloads {
    fn entries(&self) -> Result<MutexGuard<'_, Vec<Download>>> {
        let mut entries = self
            .0
            .lock()
            .map_err(|_| anyhow::anyhow!("Downloads unavailable"))?;
        entries.retain(|d| d.created.elapsed() < HISTORY);
        Ok(entries)
    }

    pub(in super::super) fn list(&self) -> Result<Value> {
        let items: Vec<_> = self
            .entries()?
            .iter()
            .filter(|d| d.active())
            .map(|d| json!({"id": d.id}))
            .collect();
        Ok(json!({"items":items, "receipts":true}))
    }

    pub(in super::super) fn received(
        &self,
        id: Uuid,
        sha256: &str,
        destination: Option<&AttachmentDestination>,
    ) -> Result<Value> {
        let mut entries = self.entries()?;
        if let Some(record) = entries.iter_mut().find(|p| p.id == id) {
            ensure!(record.sha256 == sha256, "Attachment checksum mismatch");
            // Never replace a successful receipt on duplicate ACKs, lost
            // replies or delayed failures from another connected client.
            if matches!(record.delivery, Delivery::Pending(_)) {
                let path = destination
                    .map(|dest| record.destination(dest))
                    .transpose()?;
                record.delivery = Delivery::Saved(path);
            }
        }
        Ok(json!({"received":true}))
    }

    pub(in super::super) fn failed(&self, id: Uuid, reason: AttachmentFailure) -> Result<Value> {
        if let Some(record) = self
            .entries()?
            .iter_mut()
            .find(|d| d.id == id && d.active())
        {
            record.delivery = Delivery::Pending(Some(reason));
        }
        Ok(json!({"recorded":true}))
    }

    fn enqueue(
        &self,
        context: &str,
        message: String,
        attachment_id: String,
        item: &Value,
    ) -> Result<Uuid> {
        let mut entries = self.entries()?;
        if let Some(entry) = entries.iter_mut().find(|p| {
            p.active()
                && p.context == context
                && p.message_id == message
                && p.attachment_id == attachment_id
        }) {
            entry.created = Instant::now();
            return Ok(entry.id);
        }
        ensure!(
            entries.iter().filter(|d| d.active()).count() < BATCH,
            "Download queue full. Retry after the current transfers finish."
        );
        // Evict old receipts first. A large history must never displace a pending transfer.
        if entries.len() >= CAPACITY {
            let i = entries
                .iter()
                .position(|d| !d.active())
                .context("Download queue full")?;
            entries.remove(i);
        }
        let id = Uuid::new_v4();
        entries.push(Download {
            id,
            created: Instant::now(),
            context: context.to_owned(),
            message_id: message,
            attachment_id,
            filename: item["filename"]
                .as_str()
                .context("Missing filename")?
                .to_owned(),
            sha256: item["sha256"]
                .as_str()
                .context("Missing attachment checksum")?
                .to_owned(),
            delivery: Delivery::Pending(None),
        });
        Ok(id)
    }

    fn status(&self, client: &mut Client, context: &str, ids: Option<Vec<Uuid>>) -> Result<Value> {
        if let Some(ids) = &ids {
            ensure!(
                (1..=BATCH).contains(&ids.len())
                    && ids.iter().collect::<HashSet<_>>().len() == ids.len(),
                "Select 1–64 different downloads"
            );
        }
        // Snapshot without holding the queue lock over the database call.
        let records: Vec<_> = self
            .entries()?
            .iter()
            .rev()
            .filter(|d| d.context == context && ids.as_ref().is_none_or(|v| v.contains(&d.id)))
            .take(BATCH)
            .cloned()
            .collect();
        let messages: Vec<_> = records.iter().map(|d| &d.message_id).collect();
        // Receipts must disappear from the session when their messages are
        // ignored, suppressed or moved out of this context.
        let visible: HashSet<String> = client
            .query(
                "SELECT m.id FROM pilot.messages m
            JOIN pilot.sources s ON m.id=s.message_id
            WHERE m.id=ANY($1) AND $2=ANY(m.contexts) AND s.uid IS NOT NULL AND NOT s.suppressed
            AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')",
                &[&messages, &context],
            )?
            .iter()
            .map(|r| r.get(0))
            .collect();
        let results = records.iter().filter(|d| visible.contains(&d.message_id));
        let items: Vec<_> = match ids {
            None => results.map(Download::status).collect(),
            Some(ids) => ids
                .into_iter()
                .map(|id| {
                    results
                        .clone()
                        .find(|d| d.id == id)
                        .map(Download::status)
                        .unwrap_or_else(|| json!({"download_id":id,"status":"unavailable"}))
                })
                .collect(),
        };
        Ok(json!({"items":items}))
    }
}

impl Live {
    pub(in super::super) fn attachment_source(
        &self,
        client: &mut Client,
        context: &str,
        message: &str,
        mut query: Value,
    ) -> Result<Value> {
        let before = original(client, context, message)?;
        query["source"] = json!([before.key, before.fingerprint]);
        let result = self.source(json!({"attachments":query}))?;
        ensure!(
            original(client, context, message)? == before && db::context(client, context)?,
            "Message changed. Refresh mail."
        );
        if let Some(problem) = result["problem"].as_str() {
            anyhow::bail!("{problem}");
        }
        Ok(result)
    }

    pub(in super::super) fn session_attachment(
        &self,
        client: &mut Client,
        context: &str,
        action: &str,
        args: Value,
        guard: Option<super::super::sessions::Guard>,
    ) -> Result<Value> {
        let tool: Tool = serde_json::from_value(json!({(action):args}))?;
        let result = match tool {
            Tool::MailDownloadStatus { download_ids } => {
                self.downloads.status(client, context, download_ids)?
            }
            Tool::MailAttachments { message_id } => {
                self.attachment_source(client, context, &message_id, json!({}))?
            }
            Tool::MailAttachmentRead {
                message_id,
                attachment_id,
                offset,
            } => {
                let result = self.attachment_source(client, context, &message_id,
                    json!({"attachment_id": attachment_id, "text_offset": offset.unwrap_or_default()}))?;
                ensure!(result["text"].is_string(), "Attachment text unavailable");
                result
            }
            Tool::MailDownloadAttachment {
                message_id,
                attachment_id,
            } => {
                // Resolve the selector against the current message. Avoid
                // sending any binary data through the model-facing socket.
                let list = self.attachment_source(client, context, &message_id, json!({}))?;
                let item = list["items"]
                    .as_array()
                    .and_then(|items| {
                        items
                            .iter()
                            .find(|item| item["attachment_id"] == attachment_id)
                    })
                    .context("Unknown attachment. List attachments again.")?;
                ensure!(
                    item["downloadable"] == true,
                    "Attachment exceeds the 10 MiB download limit."
                );
                // A source lookup may outlive the session. Hold the lease through enqueue.
                let mut tx = client.transaction()?;
                if let Some(guard) = guard {
                    guard.check(&mut tx)?;
                }
                let download_id =
                    self.downloads
                        .enqueue(context, message_id, attachment_id, item)?;
                tx.commit()?;
                json!({"status":"queued", "download_id":download_id, "attachment":item, "context":context})
            }
        };
        ensure!(
            result.get("data").is_none(),
            "Unexpected attachment response"
        );
        Ok(result)
    }

    pub(in super::super) fn fetch_attachment(
        &self,
        client: &mut Client,
        id: Uuid,
    ) -> Result<Value> {
        // Release the lock before I/O. Re-authorize even if the user moved
        // or ignored the message after requesting the file in a session.
        let request = self
            .downloads
            .entries()?
            .iter()
            .find(|p| p.id == id && p.active())
            .cloned()
            .context("Download expired")?;
        let mut result = self.attachment_source(
            client,
            &request.context,
            &request.message_id,
            json!({"attachment_id":request.attachment_id}),
        )?;
        ensure!(
            result["attachment_id"] == request.attachment_id
                && result["sha256"] == request.sha256
                && result["data"].is_string(),
            "Attachment changed"
        );
        result["context"] = json!(request.context);
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn queue(downloads: &Downloads, filename: &str) -> Uuid {
        downloads
            .enqueue(
                "work",
                "id".into(),
                filename.to_owned(),
                &json!({"filename":filename, "sha256":"digest"}),
            )
            .unwrap()
    }

    #[test]
    fn receipts_do_not_expire_with_pending_files_or_change_on_retries() {
        let downloads = Downloads::default();
        let id = queue(&downloads, "Paper.v2.pdf");
        let dest = AttachmentDestination {
            host: "user@desktop".into(),
            copy: 3,
        };
        assert!(downloads.received(id, "wrong", Some(&dest)).is_err());
        downloads.failed(id, AttachmentFailure::NoSpace).unwrap();
        assert_eq!(downloads.entries().unwrap()[0].status()["status"], "failed");
        downloads.received(id, "digest", Some(&dest)).unwrap();
        downloads.failed(id, AttachmentFailure::Transfer).unwrap();
        downloads.received(id, "digest", None).unwrap();
        downloads.entries().unwrap()[0].created -= EXPIRES;
        let receipt = downloads.entries().unwrap()[0].status();
        assert_eq!(receipt["status"], "saved");
        assert_eq!(
            receipt["destination"],
            "~/mrassistant-artifacts/user@desktop/work/files/attachments/Paper.v2 (3).pdf"
        );
        assert!(receipt.get("reason").is_none());
        assert_eq!(downloads.list().unwrap()["items"], json!([]));
        downloads.entries().unwrap()[0].created -= HISTORY;
        assert!(downloads.entries().unwrap().is_empty());
    }

    #[test]
    fn expired_tickets_are_distinct_and_old_receipts_do_not_displace_pending_files() {
        let downloads = Downloads::default();
        let id = queue(&downloads, "Test");
        downloads.entries().unwrap()[0].created -= EXPIRES;
        assert_eq!(
            downloads.entries().unwrap()[0].status()["status"],
            "expired"
        );
        let replacement = queue(&downloads, "Test");
        assert_ne!(replacement, id);
        for i in 0..CAPACITY + 1 {
            let saved = queue(&downloads, &format!("scan-{i}"));
            downloads.received(saved, "digest", None).unwrap();
        }
        assert_eq!(downloads.entries().unwrap().len(), CAPACITY);
        assert_eq!(
            downloads.list().unwrap()["items"],
            json!([{"id":replacement}])
        );
    }
}
