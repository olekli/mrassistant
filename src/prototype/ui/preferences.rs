//! Device-local reader settings. Never change server routing or session policy.
use super::{Key, KeyEvent, KeyModifiers};
use crate::prototype::settings_schema::{MAX_BYTES, MAX_CONTEXTS, valid_id};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use std::fs;
use std::io::{ErrorKind, Read, Write};
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};

const HEADER: &str = "\
# Navigation · Saved on this computer only
# Example
# context_order: [work, home]
# previous_context: Ctrl-Left
# next_context: Ctrl-Right
# confirm_ignore_similar: off
#
# Move contexts up or down. Unlisted contexts follow in server order.
# Use [] for server order. Quote punctuation keys in YAML.
# Reader only    [ ] { } < >
# Workspace      Ctrl-Space, Ctrl-T, Shift-Left/Right, Ctrl-Left/Right, Alt-Left/Right,
#                F9 to F12 or Alt-letter except Alt-b/h/l/s/z
#
# With confirm_ignore_similar off, :ignore-similar immediately saves a rule.
# Mistral receives excerpts of the example and eligible unread mail from that
# sender, including future mail. Apply still asks you to review the choices.
";

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
pub(crate) struct Preferences {
    context_order: Vec<String>,
    previous_context: String,
    next_context: String,
    #[serde(deserialize_with = "switch")]
    pub(super) confirm_ignore_similar: bool,
}

impl Default for Preferences {
    fn default() -> Self {
        Self {
            context_order: vec![],
            previous_context: "Ctrl-Space".into(),
            next_context: "Ctrl-T".into(),
            confirm_ignore_similar: true,
        }
    }
}

// YAML 1.2 treats on/off as strings. Also accept standard YAML booleans.
fn switch<'de, D: serde::Deserializer<'de>>(deserializer: D) -> Result<bool, D::Error> {
    #[derive(Deserialize)]
    #[serde(untagged)]
    enum Switch {
        Bool(bool),
        Name(String),
    }
    match Switch::deserialize(deserializer)? {
        Switch::Bool(value) => Ok(value),
        Switch::Name(name) if name.eq_ignore_ascii_case("on") => Ok(true),
        Switch::Name(name) if name.eq_ignore_ascii_case("off") => Ok(false),
        _ => Err(serde::de::Error::custom("Expected on, off, true or false")),
    }
}

// Generate tmux key names only from the same allowlist as the reader.
fn binding(name: &str) -> Result<(KeyEvent, Option<String>)> {
    let lower = name.to_ascii_lowercase();
    let (key, modifiers, tmux) = match lower.as_str() {
        "[" | "]" | "{" | "}" | "<" | ">" => (
            Key::Char(lower.as_bytes()[0] as char),
            KeyModifiers::NONE,
            None,
        ),
        "f9" | "f10" | "f11" | "f12" => (
            Key::F(lower[1..].parse()?),
            KeyModifiers::NONE,
            Some(lower.to_ascii_uppercase()),
        ),
        _ => {
            let invalid = || anyhow::anyhow!("Choose a shortcut listed in navigation.yaml");
            let (modifier, key) = lower.split_once('-').ok_or_else(invalid)?;
            let (modifiers, prefix) = match modifier {
                "ctrl" => (KeyModifiers::CONTROL, "C"),
                "shift" => (KeyModifiers::SHIFT, "S"),
                "alt" => (KeyModifiers::ALT, "M"),
                _ => return Err(invalid()),
            };
            let (code, tmux) = match key {
                "space" if modifier == "ctrl" => (Key::Char(' '), "Space"),
                "t" if modifier == "ctrl" => (Key::Char('t'), "t"),
                "left" => (Key::Left, "Left"),
                "right" => (Key::Right, "Right"),
                "b" | "h" | "l" | "s" | "z" if modifier == "alt" => {
                    anyhow::bail!(
                        "Alt-b, Alt-h, Alt-l, Alt-s and Alt-z are reserved for navigation"
                    )
                }
                _ if modifier == "alt"
                    && key.len() == 1
                    && key.as_bytes()[0].is_ascii_lowercase() =>
                {
                    (Key::Char(key.as_bytes()[0] as char), key)
                }
                _ => return Err(invalid()),
            };
            (code, modifiers, Some(format!("{prefix}-{tmux}")))
        }
    };
    Ok((KeyEvent::new(key, modifiers), tmux))
}

fn path() -> Result<PathBuf> {
    let root = std::env::var_os("XDG_CONFIG_HOME")
        .map(PathBuf::from)
        .filter(|dir| dir.is_absolute())
        .or_else(|| {
            std::env::var_os("HOME")
                .map(PathBuf::from)
                .filter(|dir| dir.is_absolute())
                .map(|dir| dir.join(".config"))
        })
        .context("Set HOME or XDG_CONFIG_HOME for navigation settings")?;
    Ok(root.join("mrassistant/navigation.yaml"))
}

impl Preferences {
    pub(crate) fn load() -> Result<Self> {
        Self::read(&path()?)
    }

    fn read(path: &Path) -> Result<Self> {
        let file = match fs::File::open(path) {
            Ok(file) => file,
            Err(error) if error.kind() == ErrorKind::NotFound => return Ok(Self::default()),
            Err(error) => return Err(error.into()),
        };
        let mut text = String::new();
        file.take(MAX_BYTES as u64 + 1).read_to_string(&mut text)?;
        Self::decode(&text)
    }

    fn decode(text: &str) -> Result<Self> {
        ensure!(text.len() <= MAX_BYTES, "Navigation settings too large");
        let prefs: Self = yaml_serde::from_str(text).map_err(|error| {
            let line = error.location().map_or(1, |loc| loc.line());
            anyhow::anyhow!("Invalid navigation YAML or unknown setting on line {line}")
        })?;
        let order = &prefs.context_order;
        ensure!(
            order.len() <= MAX_CONTEXTS && order.iter().all(|id| valid_id(id)),
            "Use at most {MAX_CONTEXTS} valid context IDs"
        );
        ensure!(
            order
                .iter()
                .enumerate()
                .all(|(i, id)| !order[..i].contains(id)),
            "List each context only once"
        );
        ensure!(
            binding(&prefs.previous_context)? != binding(&prefs.next_context)?,
            "Use different shortcuts for previous and next context"
        );
        Ok(prefs)
    }

    pub(crate) fn parse(text: &str, names: &[String]) -> Result<Self> {
        let prefs = Self::decode(text)?;
        // A saved file may refer to a different host. Only enforce membership
        // when editing against a known catalog.
        ensure!(
            prefs.context_order.iter().all(|name| names.contains(name)),
            "Use only active context IDs"
        );
        Ok(prefs)
    }

    pub(crate) fn rank(&self, name: &str) -> usize {
        self.context_order
            .iter()
            .position(|id| id == name)
            .unwrap_or(usize::MAX)
    }

    fn yaml(&self) -> Result<String> {
        Ok(format!("{HEADER}\n{}", yaml_serde::to_string(self)?))
    }

    pub(crate) fn render(&self, names: &[String]) -> Result<String> {
        let mut shown = self.clone();
        shown.context_order = names.to_vec();
        shown.context_order.sort_by_key(|name| self.rank(name));
        shown.yaml()
    }

    pub(crate) fn save(&self) -> Result<()> {
        self.write(&path()?)
    }

    fn write(&self, path: &Path) -> Result<()> {
        let parent = path.parent().context("Missing settings directory")?;
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(parent)?;
        let mut temp = tempfile::NamedTempFile::new_in(parent)?;
        temp.write_all(self.yaml()?.as_bytes())?;
        temp.as_file().sync_all()?;
        temp.persist(path)?;
        Ok(())
    }

    pub(crate) fn bindings(&self) -> [(KeyEvent, Option<String>); 2] {
        [&self.previous_context, &self.next_context]
            .map(|key| binding(key).expect("validated shortcut"))
    }

    pub(super) fn context_keys(&self) -> (&str, &str) {
        (&self.previous_context, &self.next_context)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    #[test]
    fn similarity_confirmation_defaults_on_and_round_trips() -> Result<()> {
        assert!(Preferences::parse("context_order: []", &[])?.confirm_ignore_similar);
        for value in ["on", "true", "off", "false"] {
            let prefs = Preferences::parse(&format!("confirm_ignore_similar: {value}"), &[])?;
            assert_eq!(prefs.confirm_ignore_similar, matches!(value, "on" | "true"));
            assert_eq!(Preferences::parse(&prefs.render(&[])?, &[])?, prefs);
        }
        assert!(Preferences::parse("confirm_ignore_similar: maybe", &[]).is_err());
        Ok(())
    }

    #[test]
    fn local_settings_round_trip_and_keep_partial_order_on_disk() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let file = dir.path().join("mrassistant/navigation.yaml");
        assert_eq!(Preferences::read(&file)?, Preferences::default());
        let names = ["orders", "home", "work"].map(String::from);
        let prefs = Preferences::parse("context_order: [work]", &names)?;
        prefs.write(&file)?;
        assert_eq!(fs::metadata(&file)?.permissions().mode() & 0o077, 0);
        assert_eq!(Preferences::read(&file)?, prefs);
        let shown = prefs.render(&names)?;
        assert!(shown.contains("# Example"));
        let displayed = Preferences::parse(&shown, &names)?;
        assert_eq!(displayed.context_order, ["work", "orders", "home"]);
        assert_eq!(prefs.rank("orders"), prefs.rank("home"));
        assert!(Preferences::parse(&shown, &names[..2]).is_err());
        assert!(!prefs.render(&names[..2])?.contains("\n- work"));
        Preferences::default().write(&file)?;
        assert_eq!(Preferences::read(&file)?, Preferences::default());
        Ok(())
    }

    #[test]
    fn punctuation_stays_in_reader_and_tmux_receives_only_safe_keys() -> Result<()> {
        let bindings =
            Preferences::parse("previous_context: '['\nnext_context: ']'", &[])?.bindings();
        assert_eq!(
            bindings,
            ['[', ']'].map(|c| (KeyEvent::new(Key::Char(c), KeyModifiers::NONE), None))
        );
        for (text, key, modifier, tmux) in [
            (
                "Ctrl-space",
                Key::Char(' '),
                KeyModifiers::CONTROL,
                "C-Space",
            ),
            ("Ctrl-t", Key::Char('t'), KeyModifiers::CONTROL, "C-t"),
            ("sHiFt-LeFt", Key::Left, KeyModifiers::SHIFT, "S-Left"),
            ("Alt-Right", Key::Right, KeyModifiers::ALT, "M-Right"),
            ("Ctrl-Left", Key::Left, KeyModifiers::CONTROL, "C-Left"),
            ("ALT-K", Key::Char('k'), KeyModifiers::ALT, "M-k"),
            ("f12", Key::F(12), KeyModifiers::NONE, "F12"),
        ] {
            let prefs =
                Preferences::parse(&format!("previous_context: '['\nnext_context: {text}"), &[])?;
            assert_eq!(
                prefs.bindings()[1],
                (KeyEvent::new(key, modifier), Some(tmux.into()))
            );
        }
        Ok(())
    }

    #[test]
    fn reject_duplicates_conflicts_and_untrusted_values() {
        for yaml in [
            "previous_context: ctrl-t",
            "next_context: ctrl-space",
            "previous_context: ']'\nnext_context: ']'",
            "previous_context: Alt-A\nnext_context: alt-a",
            "next_context: Alt-b",
            "next_context: Alt-H",
            "next_context: Alt-l",
            "next_context: ALT-S",
            "next_context: Alt-z",
            "next_context: F8",
            "next_context: F13",
            "next_context: Ctrl-w",
            "next_context: Alt-; untrusted",
            "next_context: f10\nnext_context: f11",
            "context_order: [work, work]",
            "context_order: [untrusted]",
            "untrusted: value",
        ] {
            let err = Preferences::parse(yaml, &["work".into()]).unwrap_err();
            assert!(!err.to_string().contains("untrusted"));
        }
    }
}
