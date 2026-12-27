//! Only a private live launcher may create parked terminal panes. Its routing
//! map is keyed by permanent context names, independent of display order.
use super::*;
use anyhow::Context;
use serde_json::{Value, json};

fn catalog(state: &Snapshot) -> Option<&Value> {
    state.status.live.as_ref()?.get("workspaces")
}

pub(super) fn status(app: &App, name: &str) -> String {
    let Some(catalog) = catalog(&app.state) else {
        return name.to_owned();
    };
    let binding = &catalog["routes"][name];
    let detail = &binding["workspace"];
    let state = match detail["phase"].as_str() {
        Some("preparing" | "registering") => "Preparing workspace",
        Some("ready") => match detail["git"].as_str() {
            Some("ready") => "Ready",
            Some("blocked") => "Ready · Git blocked",
            _ => "Ready · Git setup pending",
        },
        Some("failed") => "Setup failed · Ctrl-w S",
        Some("blocked") => "Blocked · operator review",
        Some("staged") => "Awaiting activation",
        _ => "Sessions disabled",
    };
    format!("{name}    ·    {state}")
}

pub(super) fn can_upload(app: &App) -> bool {
    if let Some(data) = catalog(&app.state) {
        return data["uploads"]
            .as_array()
            .is_some_and(|names| names.iter().any(|name| name == app.context()));
    }
    std::env::var("MRASSISTANT_PROTOTYPE_UPLOAD_CONTEXTS")
        .is_ok_and(|names| names.split(',').any(|name| name == app.context()))
}

pub(super) fn private(app: &App, name: &str) -> bool {
    if let Some(data) = catalog(&app.state) {
        return matches!(
            data["routes"][name]["route"].as_str(),
            Some("pod" | "disabled")
        );
    }
    std::env::var("MRASSISTANT_PROTOTYPE_POD_CONTEXTS")
        .is_ok_and(|names| names.split(',').any(|entry| entry == name))
}

fn layout(state: &mut Snapshot) -> Result<Value> {
    let data = state
        .status
        .live
        .as_ref()
        .and_then(|v| v.get("workspaces"))
        .context("Session registry unavailable · reopen after saving work")?;
    let mut list = vec![];
    for policy in &mut state.policies {
        let binding = &data["routes"][&policy.name];
        let phase = binding["workspace"]["phase"].as_str();
        let mut entry = json!(&policy);
        entry["catalog_revision"] = data["revision"].clone();
        entry["workspace"] = binding["workspace"].clone();
        match binding["route"].as_str() {
            Some("pod" | "disabled") => {
                let available = binding["route"] == "pod"
                    || matches!(
                        phase,
                        Some("preparing" | "registering" | "staged" | "failed" | "blocked")
                    );
                policy.views.retain(|v| v != "Session");
                entry["views"] = json!(policy.views);
                entry["session_route"] = binding["route"].clone();
                entry["session_providers"] = binding["providers"].clone();
                if available {
                    policy.views.push("Session".into());
                }
            }
            _ => anyhow::bail!("Session routing changed · refresh before opening Session"),
        }
        list.push(entry);
    }
    let catalog = if state.policies.iter().any(|p| p.gdpr_strict) {
        json!({"requires":"gdpr-strict","policies":list})
    } else {
        json!(list)
    };
    Ok(json!({"catalog":catalog,"uploads":data["uploads"]}))
}

impl App {
    pub(super) fn dynamic_layout(&self) -> bool {
        self.workspace && std::env::var_os("MRASSISTANT_FLEET_LAYOUT").is_some()
    }

    pub(super) fn sync_layout(&mut self, next: &mut Snapshot) -> Result<()> {
        if !self.dynamic_layout() {
            return Ok(());
        }
        // No process launch for ordinary mail changes, Git changes or setup progress.
        let prior = catalog(&self.state);
        let fresh = catalog(next);
        if !self.panes.is_empty()
            && prior.is_some()
            && prior == fresh
            && self
                .state
                .policies
                .iter()
                .map(|p| (&p.name, p.gdpr_strict))
                .eq(next.policies.iter().map(|p| (&p.name, p.gdpr_strict)))
        {
            for (p, old) in next.policies.iter_mut().zip(&self.state.policies) {
                if old.has("Session") && !p.has("Session") {
                    p.views.push("Session".into());
                }
            }
            return Ok(());
        }
        let input = layout(next)?;
        let panes = update(&input)?;
        ensure!(
            next.policies.len() == panes.len()
                && next.policies.iter().all(|p| panes.contains_key(&p.name)),
            "Incomplete session layout"
        );
        self.panes = panes;
        self.bind_context_shortcuts()?;
        Ok(())
    }
}

pub(super) fn initialize(app: &mut App) -> Result<()> {
    if app.dynamic_layout() {
        app.panes = update(&layout(&mut app.state)?)?;
    }
    Ok(())
}

fn update(input: &Value) -> Result<HashMap<String, String>> {
    let mut child =
        Command::new(std::env::var_os("MRASSISTANT_FLEET_PYTHON").context("Missing launcher")?)
            .arg("-IB")
            .arg(std::env::var_os("MRASSISTANT_FLEET_SCRIPT").context("Missing layout script")?)
            .arg("--reload-layout")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()?;
    let sent = serde_json::to_writer(
        child.stdin.take().context("Missing workspace input")?,
        input,
    );
    let output = child.wait_with_output()?;
    ensure!(
        sent.is_ok() && output.status.success(),
        "Workspace policy changed · reopen after saving work"
    );
    Ok(serde_json::from_slice(&output.stdout)?)
}
