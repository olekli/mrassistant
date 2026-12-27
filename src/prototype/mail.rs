//! Worker-side access to a dedicated Maildir. Bodies stay out of PostgreSQL.
use super::{CONTEXT, CONTEXTS, Document, Incoming, Message, Request, call, orders};
use crate::{
    contexts::Layout,
    mail::{self, Store},
    triage_decision::body_text,
};
use anyhow::{Context, Result, ensure};
use rustix::fs::{Mode, OFlags, openat};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fs::File;
use std::io::{Read, Write};
use std::os::unix::fs::MetadataExt;
use std::path::Path;

fn install(layout: &Layout) -> Result<()> {
    for (name, data) in [
        ("cur/first:2,S", include_bytes!("first.eml").as_slice()),
        ("new/reply", include_bytes!("reply.eml").as_slice()),
    ] {
        install_message(layout, name, data)?;
    }
    Ok(())
}

pub(super) fn install_message(layout: &Layout, name: &str, data: &[u8]) -> Result<()> {
    let path = layout.maildir.join("INBOX").join(name);
    if path.try_exists()? {
        ensure!(
            std::fs::read(path)? == data,
            "Sample path already holds different mail"
        );
        return Ok(());
    }
    let mut temp = tempfile::NamedTempFile::new_in(layout.maildir.join("INBOX/tmp"))?;
    temp.write_all(data)?;
    temp.persist_noclobber(path)?;
    Ok(())
}

fn fingerprint(mail: &mail::Message) -> Result<String> {
    let source = serde_json::to_vec(&(&mail.headers, &mail.body))?;
    Ok(format!("{:x}", Sha256::digest(source)))
}

fn header(message: &mail::Message, name: &str) -> String {
    message.headers[name].as_str().unwrap_or("").to_owned()
}

// Only accept one unambiguous mailbox. Do not turn a display name, an address
// list or a plus-tag into a wider sender rule. Preserve the local part.
pub(super) fn mailbox(from: &str) -> Option<String> {
    let from = from.trim();
    let address = match from.split_once('<') {
        Some((name, address)) => {
            let quoted = name
                .trim()
                .strip_prefix('"')
                .and_then(|s| s.strip_suffix('"'));
            if name.contains('>') || (name.contains('@') && quoted.is_none_or(|s| s.contains('"')))
            {
                return None;
            }
            address.strip_suffix('>')?.trim()
        }
        None => from,
    };
    let (local, domain) = address.split_once('@')?;
    if local.is_empty()
        || domain.is_empty()
        || local.starts_with('.')
        || local.ends_with('.')
        || address.contains("..")
        || !local
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b".!#$%&'*+-/=?^_`{|}~".contains(&c))
        || !domain.split('.').all(|label| {
            !label.is_empty()
                && !label.starts_with('-')
                && !label.ends_with('-')
                && label
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || c == b'-')
        })
    {
        return None;
    }
    Some(format!("{local}@{}", domain.to_ascii_lowercase()))
}

fn summary(mail: &mail::Message, use_codex: bool) -> Result<String> {
    let body = body_text(&mail.body)?;
    if !use_codex {
        return Ok(body
            .lines()
            .find(|line| !line.trim().is_empty())
            .unwrap_or("")
            .chars()
            .take(180)
            .collect());
    }
    anyhow::bail!("Synthetic mail uses local summaries")
}

pub(super) enum Source {
    Inbox,
    Seed,
    Samples,
    Orders,
}

pub(super) fn ingest(dir: &Path, source: Source, use_codex: bool) -> Result<Value> {
    ensure!(!use_codex, "Use a configured live worker for inference");
    let layout = Layout::new(&dir.join("worker"))?;
    let _poll = layout.lock_poller()?;
    if matches!(source, Source::Seed) {
        install(&layout)?;
    }
    // Load only the named examples, leaving other unindexed mail alone.
    let samples = match source {
        Source::Samples => Some(super::samples::install(&layout)?),
        Source::Orders => Some(super::order_samples::install(dir, &layout)?),
        _ => None,
    };
    let store = Store::open(&layout)?;
    store.index()?;
    let ids = if let Some(ids) = samples {
        ids
    } else {
        // Establish the initial context before evaluating replies.
        let mut ids = store.all_ids()?;
        ids.reverse();
        ids
    };
    let mut results = Vec::new();
    for id in ids {
        let mail = store.pilot_message(&id)?;
        let from = header(&mail, "From");
        let fingerprint = fingerprint(&mail)?;
        let siblings = store.routing_siblings(&id)?;
        let decision = call(
            dir,
            Request::Route {
                id: id.clone(),
                from: from.clone(),
                fingerprint: fingerprint.clone(),
                siblings: siblings.clone(),
            },
        )?;
        let route = if decision["known"] == true {
            decision
        } else {
            let mut matches = Vec::new();
            if decision["inherit"] != true {
                matches = {
                    let to = mailbox(&header(&mail, "To"));
                    CONTEXTS
                        .into_iter()
                        .filter(|context| {
                            to.as_ref()
                                .is_some_and(|s| s == &format!("{context}@example.test"))
                        })
                        .map(str::to_owned)
                        .collect()
                };
                if matches.is_empty() {
                    results.push(json!({"id":id, "route":"unmatched"}));
                    continue;
                }
            }
            let subject = header(&mail, "Subject");
            let body = body_text(&mail.body)?;
            let facts = orders::extract(&subject, &body);
            let invoice_pending =
                invoice_parts(&mail, &subject, &body).is_none_or(|parts| !parts.is_empty());
            let message = Incoming {
                id: id.clone(),
                fingerprint,
                timestamp: mail.timestamp,
                from,
                to: header(&mail, "To"),
                cc: header(&mail, "Cc"),
                date: header(&mail, "Date"),
                subject,
                invoice_pending,
                invoice_files: Vec::new(),
                summary: summary(&mail, use_codex)?,
                seen: !mail.tags.iter().any(|tag| tag == "unread"),
            };
            call(
                dir,
                Request::Ingest {
                    facts,
                    message: Box::new(message),
                    siblings,
                    contexts: matches,
                },
            )?
        };
        if route["route"] == "ignore-sender" {
            results.push(route);
            continue;
        }
        // The pilot tag identifies this isolated mailbox. Context memberships
        // live in PostgreSQL so a correction takes effect immediately.
        // Projection follows the durable receipt. Replaying a failed tag write
        // does not classify, summarize or review the message again.
        store.tag(
            &id,
            [
                format!("+{}", mail::context_tag(CONTEXT)),
                format!("+{}", mail::CLASSIFIED),
            ],
        )?;
        results.push(route);
    }
    if matches!(source, Source::Samples) {
        return call(dir, Request::SampleHistory);
    }
    Ok(json!(results))
}

// Keep the original invoice bytes outside the database. Only the digest is
// used as a path component, regardless of the filename supplied by a sender.
pub(super) fn invoice_path(dir: &Path, doc: &Document) -> Result<std::path::PathBuf> {
    ensure!(
        doc.id.len() == 64 && doc.id.bytes().all(|c| c.is_ascii_hexdigit()),
        "Invalid document ID"
    );
    Ok(dir.join("invoices").join(format!("{}.pdf", doc.id)))
}

fn invoice_parts(mail: &mail::Message, subject: &str, body: &str) -> Option<Vec<(u64, String)>> {
    let invoice = |s: &str| {
        let s = s.to_lowercase();
        s.contains("invoice") || s.contains("rechnung")
    };
    let parts = crate::pdf::pdf_attachments(mail).ok()?;
    let named = invoice(subject) || invoice(body);
    Some(
        parts
            .into_iter()
            .filter(|(_, name)| named || invoice(name))
            .collect(),
    )
}

// Run only once routing has committed the Orders membership. A failure to
// archive an attachment must never block mail delivery or human corrections.
#[cfg(feature = "prototype-server")]
pub(super) fn archive_invoices(dir: &Path, id: &str, expected: &str) -> Result<Vec<Document>> {
    let layout = Layout::new(&dir.join("worker"))?;
    let store = Store::open(&layout)?;
    let mail = store.pilot_message(id)?;
    ensure!(
        mail.id == id && fingerprint(&mail)? == expected,
        "Invoice source has changed"
    );
    let parts = invoice_parts(&mail, &header(&mail, "Subject"), &body_text(&mail.body)?)
        .context("Cannot identify invoice parts")?;
    let mut documents = Vec::new();
    for (part, name) in parts {
        let doc = archive_pdf(dir, &store, id, part, name)?;
        if !documents.iter().any(|d: &Document| d.id == doc.id) {
            documents.push(doc);
        }
    }
    Ok(documents)
}

#[cfg(feature = "prototype-server")]
fn archive_pdf(
    dir: &Path,
    store: &Store,
    message: &str,
    id: u64,
    name: String,
) -> Result<Document> {
    let root = dir.join("invoices");
    if !root.try_exists()? {
        use std::os::unix::fs::DirBuilderExt;
        std::fs::DirBuilder::new().mode(0o700).create(&root)?;
    }
    ensure!(
        root.symlink_metadata()?.is_dir(),
        "Invalid invoice directory"
    );
    let tmp = tempfile::tempdir_in(&root)?;
    let part = tmp.path().join("part");
    store.extract(message, id, &part)?;
    let bytes = std::fs::read(&part)?;
    ensure!(bytes.starts_with(b"%PDF-"), "Invalid PDF attachment");
    let doc = Document {
        id: format!("{:x}", Sha256::digest(&bytes)),
        name,
        size: bytes.len(),
    };
    let path = invoice_path(dir, &doc)?;
    if path.try_exists()? {
        ensure!(
            path.symlink_metadata()?.is_file() && std::fs::read(path)? == bytes,
            "Stored invoice differs from source"
        );
    } else {
        let mut file = tempfile::NamedTempFile::new_in(&root)?;
        file.write_all(&bytes)?;
        file.as_file().sync_all()?;
        file.persist_noclobber(path)?;
    }
    Ok(doc)
}

fn verify(row: &Message, mail: &mail::Message) -> Result<()> {
    ensure!(
        mail.id == row.mail.id
            && mail.tags.contains(&mail::context_tag(CONTEXT))
            && fingerprint(mail)? == row.mail.fingerprint,
        "Message content or visibility changed. Recheck the pilot Maildir"
    );
    Ok(())
}

pub(super) fn bodies(dir: &Path, ids: Vec<String>) -> Result<Vec<String>> {
    let count = ids.len();
    let bodies: Vec<String> = serde_json::from_value(call(
        dir,
        Request::Bodies {
            ids,
            details: false,
        },
    )?)?;
    ensure!(
        bodies.len() == count,
        "Incomplete response for selected mail"
    );
    Ok(bodies)
}

pub(super) fn read(dir: &Path, row: &Message, live: bool) -> Result<String> {
    if let Some(reply) = &row.reply {
        return Ok(reply.body.clone());
    }
    if live {
        return Ok(bodies(dir, vec![row.mail.id.clone()])?.remove(0));
    }
    let layout = Layout::new(&dir.join("worker"))?;
    let store = Store::open(&layout)?;
    let mail = store.pilot_message(&row.mail.id)?;
    verify(row, &mail)?;
    body_text(&mail.body)
}

// Resolve each component from an open directory, without following symlinks.
fn subdirectory(parent: &File, name: &Path) -> Result<File> {
    let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    Ok(openat(parent, name, flags, Mode::empty())?.into())
}

fn original(inbox: &File, relative: &Path) -> Result<Vec<u8>> {
    let folder = relative.parent().context("Missing Maildir folder")?;
    ensure!(
        folder == Path::new("cur") || folder == Path::new("new"),
        "Unexpected Maildir folder"
    );
    let name = relative.file_name().context("Missing Maildir filename")?;
    // notmuch display JSON is decoded lossily. A replaced byte could otherwise
    // select a different file which really has U+FFFD in its name.
    ensure!(
        !name.to_string_lossy().contains(char::REPLACEMENT_CHARACTER),
        "Ambiguous Maildir filename"
    );
    let parent = subdirectory(inbox, folder)?;
    let flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC;
    let mut file = File::from(openat(&parent, name, flags, Mode::empty())?);
    let meta = file.metadata()?;
    ensure!(meta.is_file() && meta.nlink() == 1, "Invalid Maildir file");
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes)?;
    Ok(bytes)
}

/// Return intact MIME sources in snapshot order. Only request IDs that the
/// state service made visible, even when a hidden sibling shares their thread.
pub(super) fn originals(dir: &Path, rows: &[&Message]) -> Result<Vec<Vec<u8>>> {
    if rows.is_empty() {
        return Ok(Vec::new());
    }
    let mut inbox = File::open(dir)?;
    for name in ["worker", "maildir", "INBOX"] {
        inbox = subdirectory(&inbox, Path::new(name))?;
    }
    let layout = Layout::new(&dir.join("worker"))?;
    let _poll = layout.lock_poller()?;
    let root = layout.maildir.join("INBOX");
    let store = Store::open(&layout)?;
    let mut result = Vec::with_capacity(rows.len());
    for batch in rows.chunks(64) {
        let messages = store.pilot_messages(CONTEXT, batch.iter().map(|r| r.mail.id.as_str()))?;
        let mut found = BTreeMap::new();
        for message in &messages {
            ensure!(
                found.insert(&message.id, message).is_none(),
                "Ambiguous pilot message"
            );
        }
        for row in batch {
            let mail = found.get(&row.mail.id).context("Missing pilot message")?;
            verify(row, mail)?;
            let [path] = mail.filename.as_slice() else {
                anyhow::bail!("Missing or ambiguous pilot message");
            };
            let relative = path
                .strip_prefix(&root)
                .context("Source outside pilot inbox")?;
            result.push(original(&inbox, relative)?);
        }
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::{File, Path, Result, mailbox, original};

    #[test]
    fn original_preserves_bytes_and_rejects_foreign_sources() -> Result<()> {
        let root = tempfile::tempdir()?;
        let inbox = File::open(root.path())?;
        let path = root.path().join("cur/mail:2,S");
        std::fs::create_dir(root.path().join("cur"))?;
        let raw = b"Subject: Test\r\n\r\n\xff\0";
        std::fs::write(&path, raw)?;
        assert_eq!(original(&inbox, Path::new("cur/mail:2,S"))?, raw);
        std::os::unix::fs::symlink(&path, root.path().join("cur/link"))?;
        std::os::unix::fs::symlink("cur", root.path().join("new"))?;
        for relative in ["cur/link", "new/mail:2,S", "cur/../cur/mail:2,S", "tmp/x"] {
            assert!(original(&inbox, Path::new(relative)).is_err());
        }
        std::fs::hard_link(&path, root.path().join("duplicate"))?;
        assert!(original(&inbox, Path::new("cur/mail:2,S")).is_err());
        Ok(())
    }

    #[test]
    fn exact_sender_preserves_local_part_and_rejects_multiple_addresses() {
        for from in [
            "Office <Oak+news@Example.ORG>",
            "Oak+news@example.org",
            "\"Oak+news@example.org\" <Oak+news@example.org>",
        ] {
            assert_eq!(mailbox(from).as_deref(), Some("Oak+news@example.org"));
        }
        for from in [
            "",
            "Oak Studio",
            "a@b, b@c",
            "a@b <b@c>",
            "<a@b>, <b@c>",
            "a@@b",
        ] {
            assert_eq!(mailbox(from), None);
        }
    }
}
