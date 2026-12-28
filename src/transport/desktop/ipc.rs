//! Private per-app Unix sockets. Existing helpers speak their local protocols
//! and never process a browser callback, an issuer response or a bearer.
use super::{Credentials, Session, oauth::LOGIN, streams};
use crate::{
    protocol::*,
    reader::{Call, FRAME, Reader, VERSION},
};
use anyhow::{Context, Result, bail, ensure};
use reqwest::Method;
use serde_json::{Value, json};
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{UnixListener, UnixStream};
use tokio::sync::Mutex;
use tokio::task::JoinSet;
use tokio::time::{interval, timeout};
use tokio_util::io::ReaderStream;

fn bind(home: &Path, name: &str) -> Result<UnixListener> {
    let path = home.join(name);
    let listener = UnixListener::bind(&path)?;
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600))?;
    Ok(listener)
}

#[derive(Clone, Copy)]
enum Kind {
    State,
    Terminal,
    Upload,
    Artifacts,
}

pub async fn listen(home: &Path, session: &mut Arc<Session>) -> Result<()> {
    let terminal = bind(home, "session.sock")?;
    let uploads = bind(home, "upload.sock")?;
    let downloads = bind(home, "artifacts.sock")?;
    let state = bind(home, "state.sock")?;
    // Drop outstanding socket work on shutdown. Only a started credential
    // exchange should survive its caller while the launcher waits for us.
    let mut workers = JoinSet::new();
    let mut watch = interval(Duration::from_secs(1));
    let number = session.profile.root();
    // Exactly one non-secret handshake. No diagnostic goes to the IPC pipe.
    println!(
        "{}",
        json!({"root":number,"installation":session.profile.installation})
    );
    let marker = home.join("login-required");
    loop {
        let (kind, accepted) = tokio::select! {
            result = state.accept() => (Kind::State, result),
            result = terminal.accept() => (Kind::Terminal, result),
            result = uploads.accept() => (Kind::Upload, result),
            result = downloads.accept() => (Kind::Artifacts, result),
            _ = watch.tick() => {
                update_login(session, &marker);
                continue;
            }
            _ = workers.join_next(), if !workers.is_empty() => continue,
        };
        let (socket, _) = accepted?;
        if socket.peer_cred()?.uid() != rustix::process::geteuid().as_raw() {
            continue;
        }
        if workers.len() >= 32 {
            continue;
        }
        let session = session.clone();
        workers.spawn(async move {
            match kind {
                Kind::State => {
                    let _ = reader(&session, socket).await;
                }
                Kind::Upload => {
                    let _ = timeout(Duration::from_secs(600), upload(&session, socket)).await;
                }
                Kind::Terminal | Kind::Artifacts => {
                    let _ = streams::run(&session, socket, matches!(kind, Kind::Terminal)).await;
                }
            }
        });
    }
}
/// Watch only the original profile. Existing sockets keep their old epoch and
/// close independently when a login changes. They never inherit a new token.
fn update_login(session: &mut Arc<Session>, marker: &Path) {
    let prompt = if let Some(store) = &session.store {
        let saved = store.read().ok().flatten();
        let interrupted = saved.as_ref().is_some_and(|p| p.rotating) && store.interrupted();
        match saved {
            Some(profile)
                if profile.active() && session.profile.compatible(&profile) && !interrupted =>
            {
                if profile.epoch != session.profile.epoch {
                    // A second reader may already be refreshing this login.
                    // Keep the sign-in notice until we can adopt it. Clearing
                    // it early would route the next request to the old grant.
                    if profile.rotating {
                        return;
                    }
                    *session = Arc::new(Session {
                        http: session.http.clone(),
                        attaches: Default::default(),
                        profile,
                        store: session.store.clone(),
                        credentials: Arc::new(Mutex::new(Credentials {
                            access: None,
                            memory: None,
                            pending: None,
                        })),
                    });
                }
                None
            }
            _ => Some(format!(
                "mrassistant login {} --profile {}",
                session.profile.origin, store.name
            )),
        }
    } else {
        // A refresh in flight holds the credentials lock. Leave the existing
        // prompt alone until the new credential is available or rejected.
        let Ok(current) = session.credentials.try_lock() else {
            return;
        };
        (!session.profile.active() || current.memory.is_none()).then(|| {
            format!(
                "restart with mrassistant app --memory-only {}",
                session.profile.origin
            )
        })
    };
    if let Some(prompt) = prompt {
        if !marker.exists() {
            let _ = std::fs::write(marker, prompt.as_bytes());
        }
    } else if marker.exists() {
        let _ = std::fs::remove_file(marker);
    }
}

async fn reader(session: &Session, mut socket: UnixStream) -> Result<()> {
    let raw = timeout(BODY, line(&mut BufReader::new(&mut socket), FRAME)).await??;
    let Ok(call) = Call::parse(&raw[..raw.len() - 1]) else {
        let mut reply =
            failure("This operation is unavailable on the HTTPS reader. Check the client version.");
        reply.push(b'\n');
        timeout(BODY, socket.write_all(&reply)).await??;
        return Ok(());
    };
    let request = async {
        let path = if call.session() { SESSIONS } else { RPC };
        let (token, caps) = session.access().await?;
        let builder = session.authorized(Method::POST, path, &token);
        let response = builder
            .header("content-type", "application/json")
            .body(call.frame()?)
            .send()
            .await?;
        let status = response.status().as_u16();
        if status != 200 {
            let message = match status {
                401 => LOGIN,
                403 => "Access disabled. Check the installation owner and app grant.",
                409 if matches!(call.request, Reader::SaveSettings { .. }) => {
                    "Settings changed. Review the current version alongside your edits."
                }
                409 => "This item changed. Refresh and compare your edits before trying again.",
                413 => "Item exceeds the reader limit.",
                422 => {
                    // Only decode known codes. Never show an upstream response verbatim.
                    let body = read_body(response, HEADER).await?;
                    let reply: Value = serde_json::from_slice(&body)?;
                    match (&call.request, reply["error"].as_str()) {
                        (Reader::Review(_), Some("invalid_deadline")) => {
                            "Invalid deadline. Use YYYY-MM-DD or DD.MM.YYYY."
                        }
                        (Reader::SaveSettings { .. }, Some("invalid_default_sender")) => {
                            "Choose a configured email address for default_sender in Mail Accounts."
                        }
                        _ => "Action declined. Refresh and check the selected item and arguments.",
                    }
                }
                426 => "Incompatible server. Upgrade the client.",
                429 => "Reader busy. Try again shortly.",
                _ => "No confirmation. Refresh and check the current state before retrying.",
            };
            return Ok::<_, anyhow::Error>(failure(message));
        }
        let mut reply = receive(response, FRAME).await?;
        if reply.last() == Some(&b'\n') {
            reply.pop();
        }
        ensure!(
            reply.len() < FRAME && !reply.contains(&b'\n'),
            "Invalid response frame"
        );
        let v: Value = serde_json::from_slice(&reply)?;
        ensure!(
            v["version"] == VERSION && v.get("result").is_some() && v.get("error").is_none(),
            "Invalid response shape"
        );
        if call.opens()
            && let Some(ticket) = v["result"].get("ticket")
        {
            session.remember(serde_json::from_value(ticket.clone())?, caps.expires, token)?;
        }
        Ok(reply)
    };
    let mut data = match timeout(Duration::from_millis(call.timeout() * 1000 - 150), request).await
    {
        Ok(Ok(reply)) => reply,
        Ok(Err(err)) if err.to_string() == LOGIN => failure(LOGIN),
        _ if !session.current() => failure(LOGIN),
        _ => failure("No confirmation. Reconnect and verify the current state before retrying."),
    };
    data.push(b'\n');
    timeout(BODY, socket.write_all(&data)).await??;
    Ok(())
}
fn failure(message: &str) -> Vec<u8> {
    serde_json::to_vec(&json!({"version":VERSION,"error":message})).unwrap()
}

async fn upload(session: &Session, mut socket: UnixStream) -> Result<()> {
    let mut input = BufReader::new(&mut socket);
    let raw = timeout(BODY, line(&mut input, HEADER)).await??;
    let file: Upload = serde_json::from_slice(&raw)?;
    let cap_response = session
        .request(Method::GET, CAPS)
        .await?
        .timeout(Duration::from_secs(10))
        .send()
        .await?;
    let caps: Capabilities = serde_json::from_slice(&receive(cap_response, 65536).await?)?;
    caps.validate()?;
    ensure!(
        caps.installation == session.profile.installation
            && caps.subject == session.profile.subject,
        "Transfer identity changed"
    );
    ensure!(file.size <= caps.max_upload, "Upload limit exceeded");
    let binding = caps
        .transfers
        .iter()
        .find(|t| t.context == file.context)
        .context("Unknown upload context")?;
    let publication = Publication::bind(file, binding)?;
    let mut prefix = serde_json::to_vec(&publication)?;
    prefix.push(b'\n');
    ensure!(prefix.len() <= HEADER, "Large file header");
    let length = prefix.len() as u64 + publication.file.size;
    let (mut output, pipe) = tokio::io::duplex(CHUNK);
    let http = session
        .request(Method::POST, UPLOAD)
        .await?
        .header("content-type", "application/octet-stream")
        .header("content-length", length)
        .body(reqwest::Body::wrap_stream(ReaderStream::with_capacity(
            pipe, CHUNK,
        )));
    let produce = async {
        let mut left = publication.file.size;
        let mut block = vec![0; CHUNK];
        if left == 0 {
            eof(&mut input).await?
        }
        output.write_all(&prefix).await?;
        while left > 0 {
            let n = input
                .read(&mut block[..left.min(CHUNK as u64) as usize])
                .await?;
            ensure!(n != 0 && session.current(), "Upload interrupted");
            left -= n as u64;
            // Do not complete a request whose local source grew.
            if left == 0 {
                eof(&mut input).await?
            }
            output.write_all(&block[..n]).await?;
        }
        output.shutdown().await?;
        Ok::<_, anyhow::Error>(())
    };
    let send = async { receive(http.send().await?, HEADER).await };
    let ((), response) = tokio::try_join!(produce, send)?;
    let receipt: Receipt = serde_json::from_slice(&response)?;
    receipt.check(&publication)?;
    let mut data = serde_json::to_vec(&receipt)?;
    data.push(b'\n');
    socket.write_all(&data).await?;
    Ok(())
}
async fn eof<R: tokio::io::AsyncRead + Unpin>(input: &mut R) -> Result<()> {
    if input.read(&mut [0]).await? != 0 {
        bail!("Unexpected upload data")
    }
    Ok(())
}
