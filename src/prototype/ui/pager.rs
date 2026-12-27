//! Fetch bodies for the visible part of a live NeoMutt mailbox. The command
//! in the rc is constant. Only a random per-projection token can select mail,
//! and the service rechecks visibility and content identity on every fetch.
use super::super::mail;
use super::READING_COLUMNS;
use anyhow::{Context, Result, ensure};
use std::collections::HashMap;
use std::fs;
use std::io::{self, Read, Write};
use std::path::Path;

type Slot = (String, String, String);
const PREFIX: &str = "mrassistant-body-";

pub(super) fn marker(token: &str) -> String {
    format!("{PREFIX}{token}\n")
}

pub(super) fn install(root: &Path, slots: &[Slot]) -> Result<()> {
    std::os::unix::fs::symlink(std::env::current_exe()?, root.join("reader"))?;
    fs::create_dir(root.join("bodies"))?;
    fs::write(root.join("slots.json"), serde_json::to_vec(slots)?)?;
    Ok(())
}

pub(super) fn collect(
    root: &Path,
    slots: &[Slot],
    bodies: &mut HashMap<String, String>,
) -> Result<()> {
    for entry in fs::read_dir(root.join("bodies"))? {
        let path = entry?.path();
        if let Some((_, _, hash)) = slots
            .iter()
            .find(|(t, _, _)| path.file_name() == Some(t.as_ref()))
        {
            bodies.insert(hash.clone(), fs::read_to_string(path)?);
        }
    }
    Ok(())
}

fn token(line: &[u8]) -> Option<&str> {
    let value = std::str::from_utf8(line)
        .ok()?
        .trim()
        .strip_prefix(PREFIX)?;
    (value.len() == 32 && value.bytes().all(|c| c.is_ascii_hexdigit())).then_some(value)
}

fn load(dir: &Path, key: &str) -> Result<String> {
    let slots: Vec<Slot> = serde_json::from_slice(&fs::read("slots.json")?)?;
    let pos = slots
        .iter()
        .position(|(id, _, _)| id == key)
        .context("Not in projection")?;
    let cache = Path::new("bodies");
    if let Ok(body) = fs::read_to_string(cache.join(key)) {
        return Ok(body);
    }
    // Read a few neighbours so repeated j/k presses stay local. The current
    // request can still succeed if an adjacent item was concurrently ignored.
    let mut group = slots[pos..]
        .iter()
        .take(6)
        .filter(|(token, _, _)| token == key || !cache.join(token).exists())
        .collect::<Vec<_>>();
    let fetch =
        |rows: &[&Slot]| mail::bodies(dir, rows.iter().map(|(_, id, _)| id.clone()).collect());
    let values = fetch(&group).or_else(|_| {
        group.truncate(1);
        fetch(&group)
    })?;
    for ((id, _, _), value) in group.iter().zip(&values) {
        ensure!(
            token(marker(id).as_bytes()).is_some(),
            "Invalid projection token"
        );
        let mut file = tempfile::NamedTempFile::new_in(cache)?;
        file.write_all(value.as_bytes())?;
        file.persist(cache.join(id))?;
    }
    values.into_iter().next().context("No message body")
}

// NeoMutt has already decoded and ordered the selected headers. Space only
// this display copy, leaving both the body and the handoff source untouched.
fn headers<'a>(
    bytes: &'a [u8],
    (width, height): (u16, u16),
    out: &mut impl Write,
) -> io::Result<&'a [u8]> {
    let Some(end) = bytes.windows(2).position(|s| s == b"\n\n") else {
        return Ok(bytes);
    };
    let Ok(fields) = std::str::from_utf8(&bytes[..end]) else {
        return Ok(bytes);
    };
    if width < 60 || fields.is_empty() {
        return Ok(bytes);
    }
    let columns = usize::from(width.min(READING_COLUMNS));
    let roomy = height >= 30 && fields.lines().count() + 18 <= usize::from(height);
    if roomy {
        // A space keeps NeoMutt in header mode. An empty line ends it.
        out.write_all(b" \n")?;
    }
    for line in fields.lines() {
        if let Some((name, value)) = line.split_once(':')
            && name.bytes().all(|b| b.is_ascii_alphabetic() || b == b'-')
        {
            if name.eq_ignore_ascii_case("cc") && value.trim().is_empty() {
                continue;
            }
            let label = line[..=name.len()]
                .strip_prefix("X-")
                .unwrap_or(&line[..=name.len()]);
            // NeoMutt hard-wraps headers even with smart_wrap.
            for (i, row) in super::fold_header(value, columns - 13).iter().enumerate() {
                let name = if i == 0 { label } else { "" };
                writeln!(out, "  {name:<11}{row}")?;
            }
        } else {
            writeln!(out, "{line}")?;
        }
    }
    if roomy {
        writeln!(out, "  {}", "─".repeat(columns - 4))?;
    }
    out.write_all(b"\n")?;
    Ok(&bytes[end + 2..])
}

pub(in super::super) fn display(dir: &Path) -> Result<()> {
    let mut raw = Vec::new();
    io::stdin()
        .lock()
        .take(2 * 1024 * 1024)
        .read_to_end(&mut raw)?;
    let mut output = io::stdout().lock();
    let raw = headers(
        &raw,
        crossterm::terminal::window_size()
            .map(|w| (w.columns, w.rows))
            .unwrap_or_default(),
        &mut output,
    )?;
    for line in raw.split_inclusive(|&byte| byte == b'\n') {
        if let Some(key) = token(line) {
            let text = load(dir, key)
                .unwrap_or_else(|_| "[Message unavailable. Refresh mail and try again.]".into());
            writeln!(output, "{text}")?;
        } else {
            output.write_all(line)?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use unicode_width::UnicodeWidthStr;
    #[test]
    fn filter_accepts_only_ephemeral_exact_tokens() {
        let id = "b".repeat(32);
        assert_eq!(token(marker(&id).as_bytes()), Some(id.as_str()));
        assert!(token(marker("../other").as_bytes()).is_none());
        assert!(token(format!("Subject: {}", marker(&id)).as_bytes()).is_none());
    }

    #[test]
    fn only_display_headers_are_aligned_and_only_tall_views_spend_rows() {
        let input =
            b"From: Alex\nCc: \nSubject: Hello: world\nX-Summary: Notes\n\nSubject: body\n\xff";
        for size in [(135, 35), (80, 24)] {
            let mut out = Vec::new();
            let body = headers(input, size, &mut out).unwrap();
            assert_eq!(body, b"Subject: body\n\xff");
            let text = std::str::from_utf8(&out).unwrap();
            assert!(text.contains("  From:      Alex\n  Subject:   Hello: world\n"));
            assert!(text.contains("  Summary:   Notes\n"));
            assert!(text.ends_with("\n\n"));
            assert_eq!(text.starts_with(" \n"), size.1 >= 30);
            assert_eq!(text.contains("──"), size.1 >= 30);
        }
        let mut out = Vec::new();
        assert_eq!(headers(input, (45, 24), &mut out).unwrap(), input);
        assert!(out.is_empty());
    }

    #[test]
    fn long_headers_stay_aligned_and_rule_follows_reading_column() {
        let value = format!("{}übermorgen.", "An offer ".repeat(7));
        let input = format!("X-Summary: {value}\n\nBody");
        let mut out = Vec::new();
        headers(input.as_bytes(), (184, 40), &mut out).unwrap();
        let text = std::str::from_utf8(&out).unwrap();
        assert!(text.contains("  Summary:   An offer"));
        assert!(text.contains("\n             übermorgen.\n"));
        assert!(
            text.lines()
                .all(|l| l.width() <= usize::from(READING_COLUMNS))
        );
        assert_eq!(text.matches('─').count(), usize::from(READING_COLUMNS) - 4);
    }
}
