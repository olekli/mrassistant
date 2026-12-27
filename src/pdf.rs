use crate::mail::Message;
use anyhow::{Context, Result, ensure};
use serde_json::Value;
use std::collections::BTreeMap;
// Descend through MIME multipart containers, not the body of attached messages.
fn pdfs(part: &Value, found: &mut BTreeMap<u64, String>) -> Result<()> {
    if let Some(children) = part.as_array() {
        for child in children {
            pdfs(child, found)?;
        }
        return Ok(());
    }
    let mime = part["content-type"]
        .as_str()
        .unwrap_or("")
        .to_ascii_lowercase();
    if mime.starts_with("multipart/") {
        return pdfs(&part["content"], found);
    }
    let filename = part["filename"].as_str().unwrap_or("");
    let disposition = part["content-disposition"].as_str().unwrap_or("");
    if disposition.eq_ignore_ascii_case("inline")
        || (filename.is_empty() && !disposition.eq_ignore_ascii_case("attachment"))
    {
        return Ok(());
    }
    if mime != "application/pdf"
        && !(mime == "application/octet-stream" && filename.to_ascii_lowercase().ends_with(".pdf"))
    {
        return Ok(());
    }
    let id = part["id"]
        .as_u64()
        .filter(|i| *i > 0)
        .context("PDF attachment missing MIME part ID")?;
    let base = filename.rsplit(['/', '\\']).next().unwrap_or("");
    let name = if base.is_empty()
        || base.len() > 255
        || base == "."
        || base == ".."
        || base.chars().any(char::is_control)
    {
        format!("attachment-{id}.pdf")
    } else {
        base.to_owned()
    };
    ensure!(found.insert(id, name).is_none(), "duplicate MIME part ID");
    Ok(())
}

pub fn pdf_attachments(message: &Message) -> Result<BTreeMap<u64, String>> {
    let mut parts = BTreeMap::new();
    pdfs(&message.body, &mut parts)?;
    Ok(parts)
}
