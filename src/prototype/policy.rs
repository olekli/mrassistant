//! The service owns the routing policy. The two reader front ends consume
//! the same resolved modes, including which mode to use on a context switch.
use super::*;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub(super) enum Processor {
    #[default]
    Default,
    Orders,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub(super) struct Policy {
    pub name: String,
    // Seed for the editable description. Never send it in reader capabilities.
    #[serde(skip)]
    pub description: Option<String>,
    #[serde(default, rename = "gdpr-strict")]
    pub gdpr_strict: bool,
    pub triage: bool,
    pub processor: Processor,
    pub ledger: Option<String>,
    pub views: Vec<String>,
    pub default_view: String,
    pub on_update: bool,
    pub daily: bool,
    #[serde(default)]
    pub update_at: Option<String>,
    #[serde(default)]
    pub fallback: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub calendar_source: Option<String>,
}

// Older launchers expect a bare array and start a Codex pane per context.
// For a strict catalog require explicit support before opening any sessions.
#[cfg(any(feature = "prototype-server", test))]
pub(super) fn capabilities(policies: &[Policy]) -> Value {
    if policies.iter().any(|p| p.gdpr_strict) {
        json!({"requires": "gdpr-strict", "policies": policies})
    } else {
        json!(policies)
    }
}

impl Policy {
    pub(super) fn has(&self, mode: &str) -> bool {
        self.views.iter().any(|label| label == mode)
    }
}

// A message can belong to a mix of automatic and manual contexts. The
// service resolves each membership once per snapshot, for both readers.
#[cfg(any(feature = "prototype-server", test))]
impl Message {
    pub(super) fn resolve_triage(&mut self, policies: &[Policy]) {
        self.triage_contexts.clear();
        if self.mail.seen || self.ignored || self.issue.is_some() {
            return;
        }
        for policy in policies {
            if policy.triage
                && self.contexts.contains(&policy.name)
                && !self.reviewed_contexts.contains(&policy.name)
            {
                self.triage_contexts.push(policy.name.clone());
            }
        }
    }
}

pub(super) fn defaults() -> Vec<Policy> {
    parse(include_str!("../../examples/prototype/context-policy.toml"))
        .expect("built-in context policies")
}

const FILE: &str = "context-policy.toml";
const STARTER: &str = include_str!("../../examples/pilot/default-contexts.toml");

pub(super) fn starter() -> Result<Vec<Policy>> {
    catalog(STARTER, true)
}

pub(super) fn init_config(dir: &Path) -> Result<()> {
    use std::os::unix::fs::DirBuilderExt;

    ensure!(
        starter()?.iter().all(|p| p.description.is_some()),
        "Missing starter context description"
    );
    std::fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(dir)?;
    super::check_private_dir(dir)?;
    let path = dir.join(FILE);
    let mut temp = tempfile::NamedTempFile::new_in(dir)?;
    temp.write_all(STARTER.as_bytes())?;
    temp.persist_noclobber(&path)
        .with_context(|| format!("Cannot create {} without overwriting", path.display()))?;
    println!("{}", path.display());
    Ok(())
}

// init-config can run before or after a migration. Keep the empty-directory
// check for everything except the one regular configuration file.
#[cfg(any(feature = "prototype-server", test))]
pub(super) fn check_new_dir(dir: &Path) -> Result<()> {
    super::check_private_dir(dir)?;
    for entry in dir.read_dir()? {
        let entry = entry?;
        ensure!(
            entry.file_name() == FILE && entry.file_type()?.is_file(),
            "Choose an empty private pilot directory or one containing only {FILE}"
        );
    }
    Ok(())
}

#[cfg(feature = "prototype-server")]
pub(super) fn load(dir: &Path) -> Result<Vec<Policy>> {
    let path = dir.join(FILE);
    if !path.try_exists()? {
        return Ok(defaults());
    }
    parse(&std::fs::read_to_string(&path)?).with_context(|| format!("Invalid {}", path.display()))
}

fn parse(text: &str) -> Result<Vec<Policy>> {
    catalog(text, false)
}

#[cfg(feature = "prototype-server")]
pub(super) fn live(path: &Path) -> Result<Vec<Policy>> {
    live_text(&std::fs::read_to_string(path)?)
}

#[cfg(feature = "prototype-server")]
pub(super) fn live_text(text: &str) -> Result<Vec<Policy>> {
    catalog(text, true)
}

fn catalog(text: &str, live: bool) -> Result<Vec<Policy>> {
    let mut doc = text.parse::<toml_edit::DocumentMut>()?;
    let names = if live {
        // Old installations may still mount the pre-retirement catalog.
        // Resolve one list for the reader, adapters and session sockets.
        doc.remove("briefing");
        let names = doc.iter().map(|(name, _)| name).collect::<Vec<_>>();
        ensure!(
            !names.is_empty() && names.len() <= 32,
            "Configure 1–32 live contexts"
        );
        ensure!(
            !(names.contains(&ORDERS) && names.contains(&"orders")),
            "Choose either {ORDERS} or orders for the order context"
        );
        for name in &names {
            crate::contexts::validate_id(name)?;
            ensure!(
                name.len() <= 32 && name.as_bytes()[0].is_ascii_lowercase(),
                "Invalid context name"
            );
        }
        names
    } else {
        CONTEXTS.to_vec()
    };
    for (name, value) in doc.iter() {
        ensure!(
            names.contains(&name) && value.is_table(),
            "Unknown pilot context {name}"
        );
        for (field, entry) in value.as_table().unwrap().iter() {
            let valid = match field {
                "processor" | "ledger" | "default_view" => entry.is_str(),
                "fallback" | "session" if live => entry.is_bool(),
                "update_at" | "calendar_source" | "description" if live => entry.is_str(),
                "triage" | "daily" | "on_update" | "gdpr-strict" => entry.is_bool(),
                _ => false,
            };
            ensure!(valid, "Unknown or invalid setting {name}.{field}");
        }
    }
    let policies = names
        .iter()
        .map(|&name| {
            let field = |key: &str| doc.get(name).and_then(|v| v.get(key));
            let flag = |key: &str, fallback| {
                field(key)
                    .and_then(toml_edit::Item::as_bool)
                    .unwrap_or(fallback)
            };
            let label = |key: &str| field(key).and_then(toml_edit::Item::as_str);
            let description = label("description").map(str::to_owned);
            ensure!(
                description
                    .as_deref()
                    .is_none_or(settings_schema::valid_description),
                "Invalid description for {name}"
            );
            let orders = matches!(name, ORDERS | "orders");
            let processor = match label("processor").unwrap_or("default") {
                "orders" if orders => Processor::Orders,
                "default" => Processor::Default,
                _ => bail!("Unknown mail processor for {name}"),
            };
            let ledger = label("ledger").map(str::to_owned);
            let invoices = ledger.as_deref() == Some("invoices") && name == FINANCE;
            ensure!(
                ledger.is_none() || (ledger.as_deref() == Some("orders") && orders) || invoices,
                "Unsupported ledger for {name}"
            );
            let triage = flag("triage", !invoices);
            let mut views = Vec::<String>::new();
            if triage {
                views.push("Triage".into());
            }
            views.extend(["Mail".into(), "Task".into()]);
            if ledger.is_some() {
                views.push("Ledger".into());
            }
            views.extend(["Briefing".into(), "Calendar".into()]);
            // A starter installation has no provisioned Work directories.
            if flag("session", !invoices) {
                views.push("Session".into());
            }
            let default_view = match label("default_view") {
                Some(mode) => views
                    .iter()
                    .find(|v| v.eq_ignore_ascii_case(mode) && *v != "Session")
                    .with_context(|| format!("Unavailable default view in {name}"))?
                    .clone(),
                None if invoices => "Ledger".into(),
                None => views[0].clone(),
            };
            let on_update = flag("on_update", processor == Processor::Orders);
            let daily = flag("daily", processor == Processor::Orders);
            ensure!(
                !(on_update || daily) || processor == Processor::Orders,
                "Order reconciliation requires the orders processor"
            );
            let update_at = label("update_at").map(str::to_owned);
            if let Some(time) = &update_at {
                ensure!(
                    time.len() == 5 && chrono::NaiveTime::parse_from_str(time, "%H:%M").is_ok(),
                    "Invalid update time for {name}"
                );
            }
            Ok(Policy {
                description,
                update_at,
                calendar_source: label("calendar_source").map(str::to_owned),
                fallback: flag("fallback", false),
                gdpr_strict: flag("gdpr-strict", false),
                name: name.into(),
                triage,
                processor,
                ledger,
                views,
                default_view,
                on_update,
                daily,
            })
        })
        .collect::<Result<Vec<_>>>()?;
    ensure!(
        !live || policies.iter().filter(|p| p.fallback).count() == 1,
        "Choose one fallback context"
    );
    for policy in &policies {
        if let Some(name) = &policy.calendar_source {
            ensure!(
                policies
                    .iter()
                    .any(|p| &p.name == name && p.calendar_source.is_none()),
                "Unknown or indirect calendar source for {}",
                policy.name
            );
        }
    }
    Ok(policies)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn init_config_before_or_after_migration_never_overwrites() {
        use std::fs;
        let tmp = tempfile::tempdir().unwrap();
        let home = tmp.path().join("fresh/home");
        let init = || {
            run(Options {
                dir: home.clone(),
                action: Action::InitConfig,
            })
        };
        init().unwrap();
        let file = home.join(FILE);
        assert_eq!(fs::read_to_string(&file).unwrap(), STARTER);
        assert_eq!(
            fs::metadata(&file).unwrap().permissions().mode() & 0o777,
            0o600
        );
        assert!(!home.join(".prototype").exists());
        check_new_dir(&home).unwrap();
        fs::write(&file, "user edits").unwrap();
        assert!(init().is_err());
        assert_eq!(fs::read_to_string(&file).unwrap(), "user edits");
        fs::remove_file(&file).unwrap();
        let marker = home.join(".prototype");
        let id = Uuid::new_v4().to_string();
        fs::write(&marker, &id).unwrap();
        init().unwrap();
        assert_eq!(fs::read_to_string(marker).unwrap(), id);
    }

    #[test]
    fn init_config_rejects_unsafe_paths_and_migration_rejects_unrelated_files() {
        use std::fs;
        use std::os::unix::fs::symlink;
        let tmp = tempfile::tempdir().unwrap();
        let home = tmp.path().join("private");
        fs::create_dir(&home).unwrap();
        fs::set_permissions(&home, fs::Permissions::from_mode(0o755)).unwrap();
        assert!(init_config(&home).is_err());
        fs::set_permissions(&home, fs::Permissions::from_mode(0o700)).unwrap();
        check_new_dir(&home).unwrap();
        let alias = tmp.path().join("alias");
        symlink(&home, &alias).unwrap();
        assert!(init_config(&alias).is_err());
        symlink(tmp.path().join("outside"), home.join(FILE)).unwrap();
        assert!(init_config(&home).is_err());
        assert!(check_new_dir(&home).is_err());
        fs::remove_file(home.join(FILE)).unwrap();
        fs::write(home.join("other"), "").unwrap();
        assert!(check_new_dir(&home).is_err());
    }

    #[test]
    fn legacy_briefing_section_is_ignored_even_when_first() {
        let legacy = "[briefing]\ntriage=false\ndefault_view='briefing'\n";
        let policies = catalog(&format!("{legacy}[work]\nfallback=true"), true).unwrap();
        assert_eq!(policies.len(), 1);
        assert_eq!(policies[0].name, "work");
        assert!(policies[0].has("Briefing"));
        assert!(catalog(legacy, true).is_err());
    }

    #[test]
    fn strict_contexts_require_a_policy_aware_launcher() {
        let legacy = defaults();
        assert!(legacy.iter().all(|p| !p.gdpr_strict));
        assert!(capabilities(&legacy).is_array());
        let mut old = json!(legacy[0]);
        old.as_object_mut().unwrap().remove("gdpr-strict");
        assert!(!serde_json::from_value::<Policy>(old).unwrap().gdpr_strict);
        for live in [true, false] {
            let source = if live {
                "[pilot]\nfallback=true\n[studio]\ngdpr-strict=true"
            } else {
                "[pilot]\ngdpr-strict=false\n[studio]\ngdpr-strict=true"
            };
            let policies = catalog(source, live).unwrap();
            assert!(!policies[0].gdpr_strict && policies[1].gdpr_strict);
            let wire = capabilities(&policies);
            assert_eq!(wire["requires"], "gdpr-strict");
            assert_eq!(wire["policies"][1]["gdpr-strict"], true);
            assert!(
                catalog(
                    &source.replace("gdpr-strict=true", "gdpr-strict='true'"),
                    live
                )
                .is_err()
            );
            assert!(catalog(&source.replace("gdpr-strict", "gdpr_strict"), live).is_err());
        }
    }

    #[test]
    fn ledger_and_triage_are_independent() {
        let result = defaults();
        assert_eq!(
            result[0].views,
            ["Triage", "Mail", "Task", "Briefing", "Calendar", "Session"]
        );
        assert_eq!(
            result[3].views,
            ["Mail", "Task", "Ledger", "Briefing", "Calendar", "Session"]
        );
        assert_eq!(result[3].default_view, "Ledger");
        let p = parse("[bestellungen]\ntriage=true\nledger='orders'\nprocessor='orders'").unwrap();
        assert!(p[3].has("Triage") && p[3].has("Ledger"));
        assert!(parse("[personal]\ntriage=false\ndefault_view='triage'").is_err());
        assert!(parse("[studio]\nprocessor='run-code'").is_err());
    }

    #[test]
    fn invoices_are_an_explicit_live_ledger_without_session_or_order_jobs() {
        let base = "[home]\nfallback=true\n";
        assert_eq!(catalog(base, true).unwrap().len(), 1);
        assert_eq!(defaults().len(), 4);
        let ordinary = catalog(&format!("{base}[invoices]"), true).unwrap();
        assert!(ordinary[1].triage && ordinary[1].ledger.is_none());
        let catalog_text = format!("{base}[invoices]\nledger='invoices'");
        let policies = catalog(&catalog_text, true).unwrap();
        let invoices = &policies[1];
        assert_eq!(
            invoices.views,
            ["Mail", "Task", "Ledger", "Briefing", "Calendar"]
        );
        assert_eq!(invoices.default_view, "Ledger");
        assert_eq!(invoices.processor, Processor::Default);
        assert!(!invoices.triage && !invoices.daily && !invoices.on_update);
        assert!(catalog(&catalog_text.replace("[invoices]", "[bestellungen]"), true).is_err());
        assert!(catalog(&catalog_text.replace("'invoices'", "'orders'"), true).is_err());
    }

    #[test]
    fn starter_catalog_is_self_contained_and_does_not_expose_instructions() {
        let policies = starter().unwrap();
        assert_eq!(
            policies.iter().map(|p| p.name.as_str()).collect::<Vec<_>>(),
            ["misc", "invoices", "orders"]
        );
        assert!(policies[0].fallback && policies[0].triage);
        assert!(policies[1].ledger.as_deref() == Some("invoices"));
        assert_eq!(policies[2].processor, Processor::Orders);
        assert_eq!(policies[2].default_view, "Ledger");
        for policy in &policies {
            assert!(
                policy
                    .description
                    .as_deref()
                    .is_some_and(settings_schema::valid_description)
            );
            assert!(!policy.has("Session"));
            assert!(json!(policy).get("description").is_none());
        }
        assert!(catalog(&format!("{STARTER}\n[bestellungen]\n"), true).is_err());
        assert!(catalog(&STARTER.replace("[orders]", "[bestellungen]"), true).is_ok());
    }
}
