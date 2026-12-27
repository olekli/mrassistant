use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashSet};
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use subtle::ConstantTimeEq;
use tokio::sync::Semaphore;

#[derive(Clone, Copy, Deserialize, Serialize, Eq, PartialEq, Hash)]
#[serde(rename_all = "snake_case")]
pub enum Provider {
    Mistral,
    #[cfg(test)]
    Fixture,
}

#[derive(Deserialize, Eq, PartialEq, Hash)]
#[serde(deny_unknown_fields)]
struct StrictModel {
    provider: Provider,
    region: String,
    model: String,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Route {
    pub provider: Provider,
    pub region: String,
    pub model: String,
    pub effort: String,
    pub max_output_tokens: u32,
    #[serde(default = "structured")]
    pub output: String,
    #[serde(default)]
    pub disabled: bool,
    // Computed at startup from the shared model policy. A route cannot self-approve.
    #[serde(skip_deserializing, rename = "gdpr-strict")]
    pub gdpr_strict: bool,
}

fn structured() -> String {
    "json_schema".into()
}

fn structured_only() -> Vec<String> {
    vec![structured()]
}

fn identifier(s: &str) -> bool {
    (1..=64).contains(&s.len())
        && s.bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Price {
    pub input_nanos: u64,
    pub cached_nanos: u64,
    pub output_nanos: u64,
    pub region_bps: u64,
}

impl Price {
    // All values are integral nanodollars. Round just once per attempt.
    pub fn estimate(&self, input: u64, cached: u64, output: u64) -> Option<u64> {
        let v = u128::from(input.checked_sub(cached)?) * u128::from(self.input_nanos)
            + u128::from(cached) * u128::from(self.cached_nanos)
            + u128::from(output) * u128::from(self.output_nanos);
        ((v * u128::from(self.region_bps) + 5000) / 10000)
            .try_into()
            .ok()
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Application {
    credential_file: PathBuf,
    #[serde(default)]
    previous_credential_file: Option<PathBuf>,
    providers: Vec<Provider>,
    regions: Vec<String>,
    models: Vec<String>,
    #[serde(default = "structured_only")]
    outputs: Vec<String>,
    max_in_flight: usize,
    pub activities: BTreeMap<String, Route>,
    #[serde(skip, default = "empty")]
    pub slots: Semaphore,
    #[serde(skip)]
    keys: Vec<[u8; 32]>,
}

fn empty() -> Semaphore {
    Semaphore::new(0)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Policy {
    pub listen: SocketAddr,
    pub certificate_file: PathBuf,
    pub private_key_file: PathBuf,
    pub mistral_key_file: PathBuf,
    pub revision: String,
    pub price_revision: String,
    #[serde(default)]
    gdpr_strict: Vec<StrictModel>,
    #[serde(default)]
    pub prices: BTreeMap<String, Price>,
    pub applications: BTreeMap<String, Application>,
}

pub fn secret(path: &Path) -> Result<String> {
    let v = std::fs::read_to_string(path)?;
    let v = v.trim_end_matches(['\r', '\n']);
    ensure!(
        (16..=512).contains(&v.len()) && v.bytes().all(|b| b.is_ascii_graphic()),
        "invalid secret"
    );
    Ok(v.to_owned())
}

fn unique<T: Eq + std::hash::Hash>(entries: &[T]) -> bool {
    !entries.is_empty() && entries.iter().collect::<HashSet<_>>().len() == entries.len()
}

// Changing model families requires a review of effort, regional availability,
// response identity and data handling. An alias cannot silently change models.
fn model_profile(model: &str) -> Option<(Provider, &'static [&'static str])> {
    match model {
        "mistral-large-4-0" => Some((Provider::Mistral, &["low", "medium", "high"])),
        "mistral-medium-3-5" | "mistral-small-2603" => Some((Provider::Mistral, &["none", "high"])),
        #[cfg(test)]
        "fixture-1" => Some((Provider::Fixture, &["none"])),
        _ => None,
    }
}

pub fn efforts(model: &str) -> &'static [&'static str] {
    model_profile(model).map_or(&[], |(_, efforts)| efforts)
}

impl Policy {
    pub fn parse(raw: &str) -> Result<Self> {
        let mut policy: Self = toml::from_str(raw)?;
        ensure!(
            identifier(&policy.revision)
                && identifier(&policy.price_revision)
                && (1..=64).contains(&policy.applications.len()),
            "invalid policy"
        );
        ensure!(
            (policy.gdpr_strict.is_empty() || unique(&policy.gdpr_strict))
                && policy.gdpr_strict.iter().all(|m| {
                    m.provider == Provider::Mistral
                        && m.region == "eu"
                        && model_profile(&m.model).is_some_and(|(p, _)| p == m.provider)
                }),
            "invalid strict model policy"
        );
        for (model, price) in &policy.prices {
            ensure!(
                !efforts(model).is_empty()
                    && price.region_bps == 11000
                    && price.cached_nanos <= price.input_nanos
                    && (1..=1_000_000).contains(&price.input_nanos)
                    && (1..=1_000_000).contains(&price.output_nanos),
                "invalid price"
            );
        }
        let mut identities = HashSet::new();
        identities.insert(<[u8; 32]>::from(Sha256::digest(secret(
            &policy.mistral_key_file,
        )?)));
        for (name, app) in &mut policy.applications {
            ensure!(
                identifier(name)
                    && unique(&app.providers)
                    && app.regions == ["eu"]
                    && unique(&app.models)
                    && unique(&app.outputs)
                    && app
                        .outputs
                        .iter()
                        .all(|s| matches!(s.as_str(), "json_schema" | "text"))
                    && app.models.iter().all(|m| !efforts(m).is_empty())
                    && (1..=32).contains(&app.max_in_flight)
                    && (1..=128).contains(&app.activities.len()),
                "invalid application"
            );
            for (activity, r) in &mut app.activities {
                ensure!(
                    identifier(activity)
                        && app.providers.contains(&r.provider)
                        && app.models.contains(&r.model)
                        && app.regions.contains(&r.region)
                        && model_profile(&r.model).is_some_and(|(provider, efforts)| {
                            provider == r.provider && efforts.contains(&r.effort.as_str())
                        })
                        && (1..=32768).contains(&r.max_output_tokens)
                        && app.outputs.contains(&r.output),
                    "invalid route"
                );
                r.gdpr_strict = policy.gdpr_strict.iter().any(|m| {
                    m.provider == r.provider && m.region == r.region && m.model == r.model
                });
            }
            app.slots.add_permits(app.max_in_flight);
            for path in std::iter::once(&app.credential_file).chain(&app.previous_credential_file) {
                let key = secret(path)?;
                ensure!(
                    key.len() >= 32
                        && key
                            .bytes()
                            .all(|b| b.is_ascii_alphanumeric() || b"-_".contains(&b)),
                    "invalid client key"
                );
                let hash = Sha256::digest(key).into();
                ensure!(identities.insert(hash), "ambiguous key");
                app.keys.push(hash);
            }
        }
        Ok(policy)
    }

    pub fn authenticate(&self, bearer: &[u8]) -> Option<(&str, &Application)> {
        let key = Sha256::digest(bearer);
        let mut found = None;
        for (name, app) in &self.applications {
            for hash in &app.keys {
                if hash.ct_eq(&key).into() {
                    found = Some((name.as_str(), app));
                }
            }
        }
        found
    }
}
