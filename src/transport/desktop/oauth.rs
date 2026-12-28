//! Public-client authorization code flow. The browser never receives an access
//! or refresh token. Only this process exchanges the one-use loopback code.
use super::store::Profile;
use crate::protocol::*;
use anyhow::{Context, Result, bail, ensure};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use reqwest::Client;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::process::{Command, Stdio};
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;
use tokio::time::timeout;
use url::Url;
use uuid::Uuid;

const CALLBACK: &str = "/mrassistant/callback";
const NETWORK: &str =
    "Could not reach the gateway or identity service. Check the VPN and TLS trust.";

/// The HTTP connector failed before the token request could be submitted.
/// A general timeout or a missing response does not imply this.
#[derive(Debug)]
pub(super) struct NotConnected;

impl std::fmt::Display for NotConnected {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(NETWORK)
    }
}

impl std::error::Error for NotConnected {}

pub const LOGIN: &str =
    "Sign in again with mrassistant login. Unconfirmed actions were not replayed.";

#[derive(Clone, Deserialize, Serialize, PartialEq)]
pub struct Endpoints {
    pub issuer: String,
    pub token_endpoint: String,
    pub authorization_endpoint: String,
    pub revocation_endpoint: String,
    pub code_challenge_methods_supported: Vec<String>,
}

impl Endpoints {
    pub fn validate(&self, m: &Metadata) -> Result<()> {
        let expected = origin(&m.issuer)?;
        ensure!(
            self.issuer == m.issuer
                && self
                    .code_challenge_methods_supported
                    .iter()
                    .any(|s| s == "S256"),
            "Issuer identity or PKCE support does not match"
        );
        for raw in [
            &self.token_endpoint,
            &self.authorization_endpoint,
            &self.revocation_endpoint,
        ] {
            let url = Url::parse(raw)
                .ok()
                .context("Malformed identity endpoint")?;
            ensure!(
                raw.len() <= 1024
                    && url.origin().ascii_serialization() == expected
                    && url.username().is_empty()
                    && url.password().is_none()
                    && url.query().is_none()
                    && url.fragment().is_none()
                    && url.as_str() == raw,
                "Untrusted identity endpoint"
            );
        }
        ensure!(
            self.token_endpoint != self.authorization_endpoint
                && self.token_endpoint != self.revocation_endpoint
                && self.authorization_endpoint != self.revocation_endpoint,
            "Ambiguous identity endpoints"
        );
        Ok(())
    }
}

#[derive(Deserialize)]
pub struct Tokens {
    pub access_token: String,
    pub refresh_token: String,
    pub(super) expires_in: u64,
    token_type: String,
}

pub struct Access {
    pub token: String,
    pub caps: Capabilities,
    pub rotate: u64,
}

pub async fn discover(http: &Client, site: &str) -> Result<(Metadata, Endpoints)> {
    let get = |url: String| async move {
        let response = http
            .get(url)
            .timeout(BODY)
            .send()
            .await
            .ok()
            .context(NETWORK)?;
        receive(response, 65536).await.ok().context(NETWORK)
    };
    let meta: Metadata = serde_json::from_slice(&get(format!("{site}{DISCOVERY}")).await?)
        .ok()
        .context("This server does not advertise a compatible mrassistant gateway")?;
    meta.validate()?;
    let issuer = origin(&meta.issuer)?;
    let endpoints: Endpoints =
        serde_json::from_slice(&get(format!("{issuer}/.well-known/openid-configuration")).await?)
            .ok()
            .context("Unexpected identity service metadata")?;
    endpoints.validate(&meta)?;
    Ok((meta, endpoints))
}

fn random() -> Result<String> {
    let mut bytes = [0u8; 32];
    rustls::crypto::aws_lc_rs::default_provider()
        .secure_random
        .fill(&mut bytes)
        .ok()
        .context("OS random source unavailable")?;
    Ok(URL_SAFE_NO_PAD.encode(bytes))
}

fn parse_callback(raw: &str, host: &str, state: &str, issuer: &str) -> Option<Result<String>> {
    let mut lines = raw.split("\r\n");
    let path = lines
        .next()?
        .strip_prefix("GET ")?
        .strip_suffix(" HTTP/1.1")?;
    let mut headers = lines
        .filter_map(|l| l.split_once(':'))
        .filter(|(k, _)| k.eq_ignore_ascii_case("host"));
    if headers.next()?.1.trim() != host || headers.next().is_some() {
        return None;
    }
    let (path, query) = path.split_once('?')?;
    if path != CALLBACK || query.contains('#') {
        return None;
    }
    let mut fields = std::collections::BTreeMap::new();
    for (name, value) in url::form_urlencoded::parse(query.as_bytes()) {
        if fields.insert(name, value).is_some() {
            return None;
        }
    }
    if fields.get("state")? != state || fields.get("iss").is_some_and(|v| v != issuer) {
        return None;
    }
    if fields.contains_key("error") {
        return Some(Err(anyhow::anyhow!("Login cancelled or denied")));
    }
    let code = fields.get("code")?;
    if code.is_empty() || code.len() > 8192 || code.chars().any(char::is_control) {
        return None;
    }
    Some(Ok(code.to_string()))
}

async fn callback(listener: TcpListener, host: &str, state: &str, issuer: &str) -> Result<String> {
    loop {
        let (mut client, peer) = listener.accept().await?;
        if !peer.ip().is_loopback() {
            continue;
        }
        let mut buf = Vec::new();
        let read = timeout(Duration::from_secs(2), async {
            let mut chunk = [0; 1024];
            while buf.len() < 16384 {
                let n = client.read(&mut chunk).await?;
                if n == 0 {
                    break;
                }
                buf.extend_from_slice(&chunk[..n]);
                if buf.windows(4).any(|p| p == b"\r\n\r\n") {
                    break;
                }
            }
            Ok::<_, std::io::Error>(())
        })
        .await;
        if !matches!(read, Ok(Ok(()))) || !buf.ends_with(b"\r\n\r\n") {
            continue;
        }
        let result = std::str::from_utf8(&buf)
            .ok()
            .and_then(|s| parse_callback(s, host, state, issuer));
        let (status, body) = if result.is_some() {
            (
                "200 OK",
                "Return to mrassistant to check sign-in. You can close this tab.",
            )
        } else {
            ("400 Bad Request", "Invalid login response.")
        };
        let reply = format!(
            "HTTP/1.1 {status}\r\nConnection: close\r\nContent-Type: text/plain\r\nCache-Control: no-store\r\nReferrer-Policy: no-referrer\r\nContent-Security-Policy: default-src 'none'\r\nContent-Length: {}\r\n\r\n{body}",
            body.len()
        );
        let _ = timeout(BODY, client.write_all(reply.as_bytes())).await;
        if let Some(result) = result {
            return result;
        }
    }
}

async fn exchange(client: &Client, endpoint: &str, fields: &[(&str, &str)]) -> Result<Tokens> {
    let res = client
        .post(endpoint)
        .form(fields)
        .timeout(Duration::from_secs(12))
        .send()
        .await
        .map_err(|error| {
            if error.is_connect() {
                anyhow::Error::new(NotConnected)
            } else {
                anyhow::anyhow!(NETWORK)
            }
        })?;
    let response = receive(res, 65536).await.ok().context(LOGIN)?;
    let tokens: Tokens = serde_json::from_slice(&response)
        .ok()
        .context("Expected an access token and a rotating refresh token")?;
    ensure!((1..=MAX_LIFE).contains(&tokens.expires_in) && tokens.token_type.eq_ignore_ascii_case("bearer") &&
        [&tokens.access_token,&tokens.refresh_token].iter().all(|t|
        (16..=16384).contains(&t.len()) && t.bytes().all(|b|b.is_ascii_graphic())),
        "Invalid or excessively long-lived credentials");
    Ok(tokens)
}

async fn check(http: &Client, site: &str, tokens: &Tokens) -> Result<Access> {
    let response = http
        .get(format!("{site}{CAPS}"))
        .header(PREFIX, "1")
        .bearer_auth(&tokens.access_token)
        .timeout(Duration::from_secs(10))
        .send()
        .await
        .ok()
        .context(NETWORK)?;
    match response.status().as_u16() {
        401 => bail!("The gateway rejected the login token. Check the issuer and token lifetime."),
        403 => bail!(
            "This login lacks mrassistant access or is not the configured installation owner."
        ),
        426 => bail!("Unsupported gateway version. Update the desktop client."),
        _ => {}
    }
    let caps: Capabilities =
        serde_json::from_slice(&receive(response, 65536).await.ok().context(NETWORK)?)
            .ok()
            .context("Invalid gateway capabilities")?;
    caps.validate()?;
    let expiry = caps.expires.min(now() + tokens.expires_in);
    let margin = (expiry.saturating_sub(now()) / 3).clamp(2, 90);
    Ok(Access {
        token: tokens.access_token.clone(),
        caps,
        rotate: expiry.saturating_sub(margin),
    })
}

pub enum Browser {
    Cli(bool),
    #[cfg(feature = "reader")]
    Prompt,
}

pub async fn sign_in(
    client: &Client,
    site: &str,
    browser: Browser,
    meta: Metadata,
    endpoints: Endpoints,
) -> Result<(Profile, Access, String)> {
    let no_browser = match browser {
        Browser::Cli(manual) => {
            eprintln!("Gateway  {site}\nIssuer   {}", meta.issuer);
            manual
        }
        #[cfg(feature = "reader")]
        Browser::Prompt => false,
    };
    let listener = TcpListener::bind("127.0.0.1:0")
        .await
        .context("Cannot open a private loopback callback")?;
    let host = listener.local_addr()?.to_string();
    let redirect = format!("http://{host}{CALLBACK}");
    let state = random()?;
    let verifier = random()?;
    let challenge = URL_SAFE_NO_PAD.encode(Sha256::digest(verifier.as_bytes()));
    let mut url = Url::parse(&endpoints.authorization_endpoint)?;
    url.query_pairs_mut().extend_pairs([
        ("client_id", meta.client_id.as_str()),
        ("response_type", "code"),
        ("redirect_uri", &redirect),
        ("scope", "user offline_access"),
        ("audience", &meta.audience),
        ("state", &state),
        ("code_challenge_method", "S256"),
        ("code_challenge", &challenge),
    ]);
    let opener = if cfg!(target_os = "macos") {
        "/usr/bin/open"
    } else {
        "/usr/bin/xdg-open"
    };
    let opened = !no_browser
        && Command::new(opener)
            .arg(url.as_str())
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .is_ok_and(|s| s.success());
    if !opened {
        // The authorization URL is private. Never put it in a tmux pane,
        // in a diagnostic, or in the reader's scrollback.
        #[cfg(feature = "reader")]
        if matches!(browser, Browser::Prompt) {
            anyhow::bail!(
                "Cannot open the browser. Run mrassistant login with --no-browser in a private terminal."
            );
        }
        eprintln!("Open this login URL in a browser on this computer\n{url}");
    }
    let waiting = timeout(
        Duration::from_secs(180),
        callback(listener, &host, &state, &meta.issuer),
    );
    // Cancellation drops only the callback listener. Once we receive a code,
    // finish exchanging and saving or revoking the grant without interruption.
    let code = match browser {
        Browser::Cli(_) => waiting.await,
        #[cfg(feature = "reader")]
        Browser::Prompt => super::prompt::wait(waiting).await?,
    }
    .context("Browser login timed out")??;
    let tokens = exchange(
        client,
        &endpoints.token_endpoint,
        &[
            ("grant_type", "authorization_code"),
            ("code", &code),
            ("client_id", &meta.client_id),
            ("redirect_uri", &redirect),
            ("code_verifier", &verifier),
        ],
    )
    .await?;
    let access = match check(client, site, &tokens).await {
        Ok(access) => access,
        Err(error) => {
            // Consent can succeed without an application grant. Discard that
            // unused grant at the issuer as well as in this process.
            revoke_at(client, &endpoints, &meta, &tokens.refresh_token).await;
            return Err(error);
        }
    };
    let profile = Profile {
        version: 1,
        origin: site.into(),
        meta,
        endpoints,
        installation: access.caps.installation.clone(),
        subject: access.caps.subject,
        epoch: Uuid::new_v4(),
        expires: access.caps.expires,
        login_until: now() + 30 * 86400,
        signed_in: true,
        rotating: false,
    };
    Ok((profile, access, tokens.refresh_token))
}

pub async fn rotate(client: &Client, profile: &Profile, refresh: &str) -> Result<Tokens> {
    let tokens = exchange(
        client,
        &profile.endpoints.token_endpoint,
        &[
            ("grant_type", "refresh_token"),
            ("client_id", &profile.meta.client_id),
            ("refresh_token", refresh),
        ],
    )
    .await?;
    ensure!(
        tokens.refresh_token != refresh,
        "Identity service did not rotate the refresh credential"
    );
    Ok(tokens)
}

pub async fn verify(client: &Client, profile: &Profile, tokens: &Tokens) -> Result<Access> {
    let access = check(client, &profile.origin, tokens).await?;
    ensure!(
        access.caps.installation == profile.installation && access.caps.subject == profile.subject,
        "Account or installation changed. Sign in again to confirm."
    );
    Ok(access)
}

pub async fn revoke(client: &Client, profile: &Profile, refresh: &str) -> bool {
    revoke_at(client, &profile.endpoints, &profile.meta, refresh).await
}

async fn revoke_at(client: &Client, endpoints: &Endpoints, meta: &Metadata, refresh: &str) -> bool {
    client
        .post(&endpoints.revocation_endpoint)
        .form(&[
            ("client_id", meta.client_id.as_str()),
            ("token_type_hint", "refresh_token"),
            ("token", refresh),
        ])
        .timeout(Duration::from_secs(3))
        .send()
        .await
        .is_ok_and(|r| r.status().is_success())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn exact_browser_callback() {
        let parse = |req: &str| parse_callback(req, "127.0.0.1:50111", "abc", "https://login.test");
        let req = "GET /mrassistant/callback?state=abc&code=123 HTTP/1.1\r\nHost: 127.0.0.1:50111\r\n\r\n";
        assert_eq!(parse(req).unwrap().unwrap(), "123");
        for bad in [
            req.replace("abc", "def"),
            req.replace("50111", "50112"),
            req.replace("code=", "state=abc&code="),
            req.replace("code=", "iss=wrong&code="),
            req.replace("/mrassistant", "/other"),
            req.replace("GET", "POST"),
        ] {
            assert!(parse(&bad).is_none());
        }
        assert!(parse(&req.replace("code=", "error=")).unwrap().is_err());
    }
}
