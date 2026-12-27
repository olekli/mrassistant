//! Only a user gesture can open a local document or navigate to an external URL.
use super::*;
use anyhow::Context;
use serde::Deserialize;

#[derive(Deserialize)]
struct Reading {
    plain: String,
    rendered: String,
    use_html: bool,
    markup: String,
    links: Vec<(String, String)>,
}

// The adapter rebuilds the fragment from an allowlist. Independently deny
// resource loads, forms, scripts and base URL changes in the local document.
const HEAD: &str = r#"<!doctype html><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; base-uri 'none'; form-action 'none'; style-src 'unsafe-inline'">
<meta name="referrer" content="no-referrer">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>mrassistant · Mail</title>
<style>
:root { color-scheme:light dark }
body { margin:2em auto; padding:0 1em; max-width:52em; font:17px/1.5 system-ui; overflow-wrap:anywhere }
table {border-collapse:collapse; max-width:100%} td,th {padding:.3em .6em;border:1px solid #8886}
blockquote {margin-left:0;padding-left:1em;border-left:3px solid #8888}
pre {white-space:pre-wrap} aside {font-size:.85em;opacity:.75;border-bottom:1px solid #8886;padding-bottom:.8em}
</style><aside>mrassistant · Local copy · External images blocked · Links open external sites</aside>
"#;

fn open(target: &std::ffi::OsStr) -> Result<()> {
    let program = if cfg!(target_os = "macos") {
        "open"
    } else {
        "xdg-open"
    };
    let status = Command::new(program)
        .arg(target)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .with_context(|| format!("Cannot start {program}"))?;
    ensure!(status.success(), "Cannot open browser with {program}");
    Ok(())
}

fn destination(value: &str) -> Option<url::Url> {
    let url = url::Url::parse(value).ok()?;
    (matches!(url.scheme(), "http" | "https")
        && url.host().is_some()
        && url.username().is_empty()
        && url.password().is_none()
        && !value.contains('\\')
        && clean(value) == value)
        .then_some(url)
}

pub(super) fn open_link(value: &str) -> Result<()> {
    let url = destination(value).context("Invalid web link")?;
    open(url.as_str().as_ref())
}

fn link_choices(links: Vec<(String, String)>) -> Vec<(String, String)> {
    use url::Position::{AfterPort, BeforeHost};
    // Number before validation so skipping a destination cannot shift the
    // references already shown in the message.
    links
        .into_iter()
        .enumerate()
        .filter_map(|(i, (raw, label))| {
            let url = destination(&raw)?;
            let host = &url[BeforeHost..AfterPort];
            let text = label.trim();
            let text = if text.is_empty() || text == raw || text == url.as_str() {
                url.path()
            } else {
                text
            };
            let title = format!("[{}]  {host}  ·  {}", i + 1, clean(text));
            Some((url.to_string(), title))
        })
        .collect()
}

impl App {
    pub(super) fn reading(&mut self, dir: &Path, key: char) -> Result<()> {
        let row = self.message().context("Select a message first")?;
        ensure!(row.slack.is_none(), "These reading options are for email");
        ensure!(
            row.reply.is_none(),
            "Choose the original message for HTML or links"
        );
        ensure!(!row.ignored && !self.disconnected, "Message unavailable");
        let hash = row.mail.fingerprint.clone();
        let reply = call(
            dir,
            Request::Bodies {
                ids: vec![row.mail.id.clone()],
                details: true,
            },
        )?;
        let mut views: Vec<Reading> = serde_json::from_value(reply)
            .context("Reading options unavailable. Check the server version or refresh mail")?;
        let view = views.pop().context("Message unavailable")?;
        match key {
            'H' => {
                let current = self.html_modes.get(&hash).copied().unwrap_or(view.use_html);
                let html = !current;
                let text = if html { view.rendered } else { view.plain };
                if text.is_empty() {
                    self.notice = if html { "Plain text only" } else { "HTML only" }.into();
                    return Ok(());
                }
                self.body = text.clone();
                self.html_modes.insert(hash.clone(), html);
                self.live_bodies.insert(hash, text);
                self.scroll = 0;
                self.notice = if html { "Rendered HTML" } else { "Plain text" }.into();
            }
            'B' => {
                let mut file = tempfile::Builder::new()
                    .prefix("mail-")
                    .suffix(".html")
                    .tempfile_in(dir.canonicalize()?)?;
                file.write_all(HEAD.as_bytes())?;
                file.write_all(view.markup.as_bytes())?;
                file.flush()?;
                open(file.path().as_os_str())?;
                self.browser_files.push(file);
                self.notice = "Opened local copy in browser".into();
            }
            'U' => {
                let links = link_choices(view.links);
                if links.is_empty() {
                    self.notice = "No web links in this message".into();
                    return Ok(());
                }
                self.input = Some(Input::links(links));
            }
            _ => unreachable!(),
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_explicit_web_destinations() {
        for s in [
            "javascript:alert(1)",
            "file:///tmp/x",
            "https://good@other.test/",
            "data:text/html,x",
            "-x",
            "https://a.test/\n",
        ] {
            assert!(destination(s).is_none());
        }
        assert_eq!(
            destination("https://a.test/a b").unwrap().as_str(),
            "https://a.test/a%20b"
        );
    }

    #[test]
    fn link_rows_match_the_original_numbers_and_show_the_true_host_first() {
        let rows = link_choices(vec![
            ("https://one.example/path".into(), "Details".into()),
            ("https://one.example@fake.example/".into(), "Details".into()),
            ("https://Two.example:8443/a b".into(), "Details".into()),
            (
                "https://three.example/path?token=long".into(),
                String::new(),
            ),
        ]);
        assert_eq!(rows.len(), 3);
        assert_eq!(rows[0].1, "[1]  one.example  ·  Details");
        assert_eq!(rows[1].1, "[3]  two.example:8443  ·  Details");
        assert_eq!(rows[1].0, "https://two.example:8443/a%20b");
        assert_eq!(rows[2].1, "[4]  three.example  ·  /path");
    }
}
