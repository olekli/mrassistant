//! One immutable owner per installation. Signing keys can rotate independently.
//! Never derive a URL from a bearer token. No login database or admin endpoint.
use super::{Config, Fault};
use crate::protocol::{BODY, MAX_LIFE, Metadata, http, now, origin, receive};
use anyhow::{Context, Result, ensure};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use jsonwebtoken::{Algorithm, DecodingKey, Validation, decode};
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::collections::{BTreeSet, HashMap};
use std::time::{Duration, Instant};
use tokio::sync::Mutex;
use uuid::Uuid;

const RELOAD: Duration = Duration::from_secs(60);
const STALE: Duration = Duration::from_secs(300);
const THROTTLE: Duration = Duration::from_secs(10);

#[derive(Deserialize)]
struct Discovery {
    issuer: String,
    jwks_uri: String,
}
#[derive(Deserialize)]
struct Keys {
    keys: Vec<Key>,
}

#[derive(Deserialize)]
struct Key {
    kty: String,
    kid: String,
    alg: Option<String>,
    #[serde(rename = "use")]
    purpose: Option<String>,
    n: Option<String>,
    e: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Header {
    alg: String,
    typ: String,
    kid: String,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum Audience {
    One(String),
    Many(Vec<String>),
}

#[derive(Deserialize)]
struct Claims {
    iss: String,
    sub: String,
    client_id: String,
    aud: Audience,
    exp: u64,
    iat: u64,
    #[serde(default, deserialize_with = "present")]
    nbf: Option<u64>,
    #[serde(default, deserialize_with = "present")]
    scope: Option<String>,
    #[serde(default, deserialize_with = "present")]
    scp: Option<Vec<String>>,
    #[serde(default, deserialize_with = "present")]
    token_use: Option<String>,
    #[serde(default, deserialize_with = "present")]
    azp: Option<String>,
}

fn present<'de, D: serde::Deserializer<'de>, T: Deserialize<'de>>(
    d: D,
) -> Result<Option<T>, D::Error> {
    T::deserialize(d).map(Some)
}

impl Claims {
    fn check(&self, meta: &Metadata, owner: Uuid, time: u64) -> Result<(), Fault> {
        if self.iss != meta.issuer
            || self.client_id != meta.client_id
            || self.azp.as_ref().is_some_and(|s| s != &meta.client_id)
            || self.token_use.as_deref().is_some_and(|s| s != "access")
            || self.iat > time + 30
            || self.exp <= time
            || self.exp <= self.iat
            || self.exp - self.iat > MAX_LIFE
            || self.exp > time + MAX_LIFE + 30
            || self.nbf.is_some_and(|t| t > time + 30 || t >= self.exp)
        {
            return Err(Fault::Login);
        }
        let audience = match &self.aud {
            Audience::One(s) => s == &meta.audience,
            Audience::Many(a) => a.len() == 1 && a[0] == meta.audience,
        };
        let short = self
            .scp
            .as_ref()
            .map(|s| s.iter().map(String::as_str).collect::<BTreeSet<_>>());
        let long = self
            .scope
            .as_ref()
            .map(|s| s.split_ascii_whitespace().collect::<BTreeSet<_>>());
        if short.is_some() && long.is_some() && short != long {
            return Err(Fault::Login);
        }
        let scopes = short.or(long).unwrap_or_default();
        if self.sub != owner.to_string()
            || !audience
            || !scopes.contains("user")
            || scopes
                .iter()
                .any(|s| !matches!(*s, "user" | "offline_access"))
        {
            return Err(Fault::Denied);
        }
        Ok(())
    }
}

#[derive(Clone, Copy)]
pub struct Grant {
    pub expires: u64,
    // At most one accepted (iss, sub, client, audience) tuple per process.
    // Open tickets also require the identical token, including during rotation.
    pub fingerprint: [u8; 32],
}

#[derive(Default)]
struct Cache {
    keys: HashMap<String, DecodingKey>,
    loaded: Option<Instant>,
    attempted: Option<Instant>,
}

pub struct Authority {
    http: reqwest::Client,
    meta: Metadata,
    jwks: String,
    owner: Uuid,
    cache: Mutex<Cache>,
}

impl Authority {
    pub fn new(cfg: &Config) -> Result<Self> {
        let meta = cfg.metadata();
        meta.validate()?;
        ensure!(!cfg.owner.is_nil(), "Missing owner");
        let host = origin(&cfg.issuer)?;
        let jwks = url::Url::parse(&cfg.jwks)?;
        ensure!(
            jwks.origin().ascii_serialization() == host
                && jwks.username().is_empty()
                && jwks.password().is_none()
                && jwks.fragment().is_none()
                && jwks.query().is_none(),
            "Use the issuer's pinned HTTPS JWKS endpoint"
        );
        let mut builder = http().timeout(BODY);
        if let Some(path) = &cfg.issuer_ca {
            builder = builder
                .add_root_certificate(reqwest::Certificate::from_pem(&std::fs::read(path)?)?);
        }
        Ok(Self {
            http: builder.build()?,
            meta,
            jwks: cfg.jwks.clone(),
            owner: cfg.owner,
            cache: Default::default(),
        })
    }

    pub async fn discover(&self) -> Result<()> {
        let url = format!(
            "{}/.well-known/openid-configuration",
            origin(&self.meta.issuer)?
        );
        let doc: Discovery =
            serde_json::from_slice(&receive(self.http.get(url).send().await?, 64 * 1024).await?)?;
        ensure!(
            doc.issuer == self.meta.issuer && doc.jwks_uri == self.jwks,
            "Incorrect discovery identity"
        );
        self.keys(None)
            .await
            .map_err(|_| anyhow::anyhow!("No valid JWKS"))?;
        Ok(())
    }

    pub async fn ready(&self) -> bool {
        self.keys(None).await.is_ok()
    }

    async fn fetch(&self) -> Result<HashMap<String, DecodingKey>> {
        let data = receive(self.http.get(&self.jwks).send().await?, 256 * 1024).await?;
        let set: Keys = serde_json::from_slice(&data)?;
        ensure!(set.keys.len() <= 64, "Excessive key count");
        let mut keys = HashMap::new();
        for k in set.keys {
            if k.kty != "RSA"
                || k.alg.as_deref().is_some_and(|a| a != "RS256")
                || k.purpose.as_deref().is_some_and(|s| s != "sig")
            {
                continue;
            }
            let key = DecodingKey::from_rsa_components(
                &k.n.context("missing n")?,
                &k.e.context("missing e")?,
            )?;
            ensure!(
                !k.kid.is_empty() && k.kid.len() <= 256 && keys.insert(k.kid, key).is_none(),
                "Ambiguous signing key"
            );
        }
        ensure!(!keys.is_empty(), "No usable keys");
        Ok(keys)
    }

    async fn keys(&self, kid: Option<&str>) -> Result<Option<DecodingKey>, Fault> {
        let mut cache = self.cache.lock().await;
        let missed = kid.is_some_and(|k| !cache.keys.contains_key(k));
        if (missed || cache.loaded.is_none_or(|t| t.elapsed() >= RELOAD))
            && cache.attempted.is_none_or(|t| t.elapsed() >= THROTTLE)
        {
            cache.attempted = Some(Instant::now());
            match self.fetch().await {
                Ok(keys) => {
                    cache.keys = keys;
                    cache.loaded = Some(Instant::now());
                }
                Err(_) => eprintln!("event=jwks_refresh_failed"),
            }
        }
        if cache.loaded.is_none_or(|t| t.elapsed() >= STALE) {
            return Err(Fault::Unavailable);
        }
        match kid {
            Some(id) => cache.keys.get(id).cloned().map(Some).ok_or(Fault::Login),
            None => Ok(None),
        }
    }

    pub async fn verify(&self, token: &str) -> Result<Grant, Fault> {
        if !(20..=16384).contains(&token.len()) {
            return Err(Fault::Login);
        }
        let raw = token.split('.').next().ok_or(Fault::Login)?;
        let head: Header =
            serde_json::from_slice(&URL_SAFE_NO_PAD.decode(raw).map_err(|_| Fault::Login)?)
                .map_err(|_| Fault::Login)?;
        if head.alg != "RS256"
            || !matches!(head.typ.as_str(), "JWT" | "at+jwt")
            || head.kid.is_empty()
            || head.kid.len() > 256
        {
            return Err(Fault::Login);
        }
        let key = self.keys(Some(&head.kid)).await?.ok_or(Fault::Login)?;
        let mut policy = Validation::new(Algorithm::RS256);
        policy.set_issuer(&[&self.meta.issuer]);
        policy.leeway = 30;
        policy.validate_nbf = true;
        // Exact audience and owner checked after verifying the signature. This also
        // distinguishes a valid login missing the grant from an invalid token.
        policy.validate_aud = false;
        let claims = decode::<Claims>(token, &key, &policy)
            .map_err(|_| Fault::Login)?
            .claims;
        claims.check(&self.meta, self.owner, now())?;
        Ok(Grant {
            expires: claims.exp,
            fingerprint: Sha256::digest(token.as_bytes()).into(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn exact_owner_scope_and_lifetime() {
        let owner = Uuid::new_v4();
        let m = Metadata {
            issuer: "https://identity.test".into(),
            client_id: "desktop".into(),
            audience: "reader".into(),
            min_protocol: 1,
            max_protocol: 1,
        };
        let raw = json!({"iss":m.issuer,"client_id":m.client_id,"sub":owner,"iat":90,"exp":690,"aud":["reader"],"scp":["user","offline_access"]});
        let check =
            |v| serde_json::from_value::<Claims>(v).is_ok_and(|c| c.check(&m, owner, 100).is_ok());
        assert!(check(raw.clone()));
        let mut string = raw.clone();
        string.as_object_mut().unwrap().remove("scp");
        string["scope"] = json!("offline_access user");
        assert!(check(string));
        for (k, v) in [
            ("iss", json!("https://other.test")),
            ("sub", json!(Uuid::new_v4())),
            ("exp", json!(100)),
            ("exp", json!(691)),
            ("iat", json!(150)),
            ("iat", json!("90")),
            ("nbf", json!(131)),
            ("nbf", json!(null)),
            ("client_id", json!("other")),
            ("azp", json!("other")),
            ("aud", json!(["reader", "other"])),
            ("aud", json!("desktop")),
            ("aud", json!([])),
            ("scope", json!("user")),
            ("scp", json!(["service"])),
            ("scp", json!(["user", "admin"])),
            ("token_use", json!("id")),
        ] {
            let mut candidate = raw.clone();
            candidate[k] = v;
            assert!(!check(candidate), "{k}");
        }
    }
}
