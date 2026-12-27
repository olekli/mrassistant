use anyhow::{Context, Result, ensure};
#[cfg(feature = "prototype-server")]
use chrono::NaiveDate;
use serde_json::Value;
use std::{
    fmt::Write as _,
    io::{Seek, Write},
    process::{Command, Stdio},
};

#[cfg(feature = "prototype-server")]
pub(crate) fn source_date(header: Option<&str>, timestamp: i64) -> Result<NaiveDate> {
    if let Some(date) = header.and_then(|d| chrono::DateTime::parse_from_rfc2822(d).ok()) {
        return Ok(date.date_naive());
    }
    Ok(chrono::DateTime::from_timestamp(timestamp, 0)
        .context("invalid indexed mail timestamp")?
        .date_naive())
}

fn html_text(content: &str) -> Result<String> {
    let mut input = tempfile::tempfile()?;
    input.write_all(content.as_bytes())?;
    input.rewind()?;
    let output = Command::new("python3")
        .args(["-I", "-c", include_str!("triage_html.py")])
        .stdin(Stdio::from(input))
        .output()
        .context("render HTML mail with Python 3")?;
    ensure!(output.status.success(), "HTML mail rendering failed");
    String::from_utf8(output.stdout).context("invalid rendered HTML mail")
}

// Keep one readable alternative, and skip binary parts and MIME attachments.
pub(crate) fn body_text(part: &Value) -> Result<String> {
    if part["content-disposition"]
        .as_str()
        .is_some_and(|s| s.eq_ignore_ascii_case("attachment"))
    {
        return Ok(String::new());
    }
    let kind = part["content-type"]
        .as_str()
        .unwrap_or("")
        .to_ascii_lowercase();
    let content = &part["content"];
    if kind == "text/html" {
        return html_text(content.as_str().unwrap_or(""));
    }
    if kind.starts_with("text/") {
        return Ok(content.as_str().unwrap_or("").to_owned());
    }
    if kind == "message/rfc822" {
        let mut text = String::new();
        if let Some(forwards) = content.as_array() {
            for forward in forwards {
                text.push_str("Forwarded message\n");
                append_headers(&mut text, &forward["headers"]);
                text.push('\n');
                text.push_str(&body_text(&forward["body"])?);
                text.push('\n');
            }
        }
        return Ok(text);
    }
    if kind == "multipart/alternative" {
        if let Some(alternatives) = content.as_array() {
            // Prefer plain text, then the richest remaining readable alternative.
            for child in alternatives
                .iter()
                .filter(|p| p["content-type"] == "text/plain")
                .chain(
                    alternatives
                        .iter()
                        .rev()
                        .filter(|p| p["content-type"] != "text/plain"),
                )
            {
                let text = body_text(child)?;
                if !text.trim().is_empty() {
                    return Ok(text);
                }
            }
        }
        return Ok(String::new());
    }
    let mut text = String::new();
    let children = if kind.starts_with("multipart/") {
        content.as_array()
    } else {
        part.as_array()
    };
    if let Some(parts) = children {
        for child in parts {
            let section = body_text(child)?;
            if !section.is_empty() {
                if !text.is_empty() && !text.ends_with('\n') {
                    text.push('\n');
                }
                text.push_str(&section);
            }
        }
    }
    Ok(text)
}

fn append_headers(transcript: &mut String, headers: &Value) {
    if let Some(headers) = headers.as_object() {
        for (name, value) in headers {
            if let Some(value) = value.as_str() {
                writeln!(transcript, "{name}: {value}").unwrap();
            }
        }
    }
}
