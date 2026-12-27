use crate::contexts::Layout;
use anyhow::{Context, Result, ensure};

use serde::{Deserialize, Serialize};
use serde_json::Value;

use std::io::Write;
use std::process::Command;
use tempfile::NamedTempFile;

pub(crate) const CLASSIFIED: &str = "mrassistant-classified";

pub fn context_tag(id: &str) -> String {
    format!("ctx-{id}")
}

// notmuch's infix query parser escapes a quote inside a quoted term by doubling it.
fn quoted(value: &str) -> Result<String> {
    ensure!(
        !value.is_empty() && !value.chars().any(char::is_control),
        "empty or invalid search term"
    );
    Ok(format!("\"{}\"", value.replace('"', "\"\"")))
}

pub struct Store {
    config: NamedTempFile,
}

#[derive(Deserialize, Serialize)]
pub struct Message {
    pub id: String,
    // notmuch may return multiple source files for a single Message-ID.
    // Never expose local paths in serialized messages.
    #[cfg(feature = "reader")]
    #[serde(default, skip_serializing)]
    pub(crate) filename: Vec<std::path::PathBuf>,
    #[serde(default, skip_serializing)]
    pub timestamp: i64,
    pub headers: Value,
    #[serde(default)] // notmuch show --body=false
    pub body: Value,
    pub tags: Vec<String>,
}

impl Store {
    pub fn open(layout: &Layout) -> Result<Self> {
        // Absolute paths are resolved at runtime so the same data can be mounted elsewhere.
        let mut config = NamedTempFile::new()?;
        let index = layout.root.join("index");
        std::fs::create_dir_all(&index)?;
        let config_path = |p: &std::path::Path| -> Result<String> {
            let s = p.to_str().context("notmuch requires a UTF-8 data path")?;
            ensure!(!s.contains(['\n', '\r']), "newline in data path");
            Ok(s.replace('\\', "\\\\"))
        };
        writeln!(
            config,
            "[database]\npath={}\nmail_root={}\n[new]\ntags=inbox;unread\nignore=.mbsyncstate;.uidvalidity\n[maildir]\nsynchronize_flags=true",
            config_path(&index)?,
            config_path(&layout.maildir)?
        )?;
        Ok(Self { config })
    }

    fn command(&self) -> Command {
        let mut cmd = Command::new("notmuch");
        cmd.env("NOTMUCH_CONFIG", self.config.path())
            .env_remove("NOTMUCH_DATABASE");
        cmd
    }

    fn output(&self, args: &[&str]) -> Result<Vec<u8>> {
        let output = self
            .command()
            .args(args)
            .output()
            .context("start notmuch")?;
        ensure!(
            output.status.success(),
            "notmuch {} failed ({}): {}",
            args[0],
            output.status,
            String::from_utf8_lossy(&output.stderr).trim()
        );
        Ok(output.stdout)
    }

    pub fn index(&self) -> Result<()> {
        self.output(&["new", "--no-hooks"])?;
        Ok(())
    }

    fn ids(&self, output: &str, query: &str) -> Result<Vec<String>> {
        let bytes = self.output(&["search", "--format=json", "--exclude=false", output, query])?;
        serde_json::from_slice(&bytes).context("parse notmuch search results")
    }

    pub fn all_ids(&self) -> Result<Vec<String>> {
        self.ids("--output=messages", "*")
    }

    #[cfg(feature = "reader")]
    pub fn phrase_ids(&self, context: &str, phrase: &str) -> Result<Vec<String>> {
        self.ids(
            "--output=messages",
            &format!(
                "tag:{} and {}",
                quoted(&context_tag(context))?,
                quoted(phrase)?
            ),
        )
    }

    fn messages(&self, query: &str) -> Result<Vec<Message>> {
        self.show(query, "--include-html")
    }

    fn show(&self, query: &str, content: &str) -> Result<Vec<Message>> {
        let raw = self.output(&[
            "show",
            "--format=json",
            "--entire-thread=false",
            "--exclude=false",
            content,
            query,
        ])?;
        // notmuch may emit raw non-UTF-8 bytes from a MIME part in a JSON string.
        // Replace undecodable bytes in the display copy and still validate the JSON.
        let text = String::from_utf8_lossy(&raw);
        let tree: Value = serde_json::from_str(&text).context("parse notmuch show results")?;
        let mut messages = Vec::new();
        collect_matches(tree, &mut messages)?;
        Ok(messages)
    }

    pub fn message(&self, id: &str) -> Result<Message> {
        let mut found = self.messages(&format!("id:{}", quoted(id)?))?;
        ensure!(
            found.len() == 1 && found[0].id == id,
            "indexed message unavailable"
        );
        Ok(found.remove(0))
    }

    // notmuch may collapse different files with the same Message-ID into
    // one hit. Refuse an ambiguous source even when the thread is unique.
    #[cfg(feature = "reader")]
    pub fn pilot_message(&self, id: &str) -> Result<Message> {
        let files = self.ids("--output=files", &format!("id:{}", quoted(id)?))?;
        ensure!(files.len() == 1, "Missing or ambiguous pilot message");
        self.message(id)
    }

    #[cfg(feature = "reader")]
    pub(crate) fn pilot_messages<'a>(
        &self,
        context: &str,
        ids: impl Iterator<Item = &'a str>,
    ) -> Result<Vec<Message>> {
        let terms = ids
            .map(|id| Ok(format!("id:{}", quoted(id)?)))
            .collect::<Result<Vec<_>>>()?;
        ensure!(!terms.is_empty(), "Missing pilot message IDs");
        let tag = quoted(&context_tag(context))?;
        self.messages(&format!("tag:{tag} and ({})", terms.join(" or ")))
    }

    /// Routing only. The new message has no context tag yet.
    #[cfg(feature = "reader")]
    pub fn routing_siblings(&self, id: &str) -> Result<Vec<String>> {
        let threads = self.ids("--output=threads", &format!("id:{}", quoted(id)?))?;
        ensure!(threads.len() == 1, "ambiguous mail thread");
        let mut ids = self.ids(
            "--output=messages",
            &format!("thread:{}", quoted(&threads[0])?),
        )?;
        ids.retain(|other| other != id);
        Ok(ids)
    }

    #[cfg(feature = "prototype-server")]
    pub fn extract(&self, id: &str, part: u64, path: &std::path::Path) -> Result<()> {
        let output = std::fs::File::create_new(path)?;
        let status = self
            .command()
            .args(["show", "--format=raw"])
            .arg(format!("--part={part}"))
            .arg(format!("id:{}", quoted(id)?))
            .stdout(output)
            .status()
            .context("extract notmuch MIME part")?;
        ensure!(
            status.success(),
            "notmuch MIME extraction failed ({status})"
        );
        Ok(())
    }

    pub fn tag(&self, id: &str, changes: impl IntoIterator<Item = String>) -> Result<()> {
        self.tag_query(&format!("id:{}", quoted(id)?), changes)
    }

    fn tag_query(&self, query: &str, changes: impl IntoIterator<Item = String>) -> Result<()> {
        let status = self
            .command()
            .arg("tag")
            .args(changes)
            .arg("--")
            .arg(query)
            .status()
            .context("apply mail tags")?;
        ensure!(status.success(), "notmuch tag failed ({status})");
        Ok(())
    }
}

// notmuch represents threads as nested arrays with null placeholders for nonmatches.
// Never descend into a message object to look for other matches.
fn collect_matches(value: Value, out: &mut Vec<Message>) -> Result<()> {
    match value {
        Value::Array(values) => {
            for item in values {
                collect_matches(item, out)?;
            }
        }
        Value::Null => {}
        Value::Object(_) => {
            if value["match"] == true {
                out.push(serde_json::from_value(value).context("invalid notmuch message")?);
            }
        }
        _ => anyhow::bail!("unexpected notmuch thread structure"),
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn quotes_keep_a_message_id_or_phrase_in_a_single_query_term() -> Result<()> {
        assert_eq!(
            quoted("hello\" or tag:ctx-other or \"world")?,
            "\"hello\"\" or tag:ctx-other or \"\"world\""
        );
        assert!(quoted("line\nbreak").is_err());
        Ok(())
    }

    #[test]
    fn replies_below_a_nonmatching_parent_are_visible_without_the_parent() -> Result<()> {
        let tree = json!([[[null, [[{"match": false, "id":"other"}, [
            [{"match":true,"id":"ours","tags":["ctx-work"],"headers":{},"body":[]}, []]
        ]]]]]]);
        let mut messages = Vec::new();
        collect_matches(tree, &mut messages)?;
        assert_eq!(messages.len(), 1);
        assert_eq!(messages[0].id, "ours");
        Ok(())
    }
}
