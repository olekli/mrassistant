use super::{Fault, Gateway, auth::Grant};
use crate::{
    protocol::*,
    reader::{self, Call, FRAME},
};
use bytes::Bytes;
use http_body_util::{BodyExt, Full, Limited};
use hyper::{Request, Response, body::Incoming};
use serde::Serialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::convert::Infallible;
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::io::{AsyncWriteExt, BufReader};
use tokio::time::timeout;
use uuid::Uuid;

pub(super) type Reply = Response<Full<Bytes>>;
pub(super) type Req = Request<Incoming>;
type Answer<T> = Result<T, Fault>;

fn json_response(status: u16, value: impl Serialize) -> Reply {
    Response::builder()
        .status(status)
        .header("content-type", "application/json")
        .body(Full::new(
            serde_json::to_vec(&value).expect("json response").into(),
        ))
        .unwrap()
}
impl Fault {
    fn response(self, id: Uuid) -> Reply {
        let (status, code, retry) = match self {
            Self::Login => (401, "sign_in", "login"),
            Self::Denied => (403, "access_denied", "never"),
            Self::Missing => (404, "unknown_route", "never"),
            Self::Invalid => (400, "invalid_request", "never"),
            Self::Version => (426, "incompatible", "upgrade"),
            Self::Conflict => (409, "changed", "refresh"),
            Self::TooLarge => (413, "too_large", "never"),
            Self::Throttled => (429, "busy", "later"),
            Self::Unavailable => (503, "unavailable", "later"),
            Self::Timeout => (408, "timeout", "refresh"),
            Self::Uncertain => (502, "unconfirmed", "reconcile"),
            Self::Rejected => (422, "rejected", "refresh"),
            Self::InvalidDeadline => (422, "invalid_deadline", "never"),
            Self::InvalidSender => (422, "invalid_default_sender", "never"),
        };
        json_response(status, json!({"error":code,"request_id":id,"retry":retry}))
    }
}

pub(super) fn header<'a>(req: &'a Req, name: &str) -> Answer<&'a str> {
    let mut values = req.headers().get_all(name).iter();
    let first = values
        .next()
        .ok_or(Fault::Invalid)?
        .to_str()
        .map_err(|_| Fault::Invalid)?;
    if values.next().is_some() {
        return Err(Fault::Invalid);
    }
    Ok(first)
}

fn route(path: &str) -> Option<&'static str> {
    [
        DISCOVERY, CAPS, RPC, SESSIONS, TERMINAL, RENEW, UPLOAD, ARTIFACTS,
    ]
    .into_iter()
    .find(|&v| v == path)
}

pub(super) async fn handle(state: Arc<Gateway>, req: Req) -> Result<Reply, Infallible> {
    let start = Instant::now();
    let id = Uuid::new_v4();
    let path = route(req.uri().path());
    let input = hyper::body::Body::size_hint(req.body())
        .exact()
        .unwrap_or_default();
    let result = match path {
        Some(known) => dispatch(state, req, known).await,
        None => Err(Fault::Missing),
    };
    let mut res = result.unwrap_or_else(|fault| fault.response(id));
    let output = hyper::body::Body::size_hint(res.body())
        .exact()
        .unwrap_or_default();
    res.headers_mut()
        .insert("cache-control", "no-store".parse().unwrap());
    res.headers_mut()
        .insert("x-content-type-options", "nosniff".parse().unwrap());
    res.headers_mut()
        .insert("x-request-id", id.to_string().parse().unwrap());
    eprintln!(
        "event=request id={id} route={} status={} ms={} input={input} output={output}",
        path.unwrap_or("unknown"),
        res.status().as_u16(),
        start.elapsed().as_millis()
    );
    Ok(res)
}

async fn dispatch(g: Arc<Gateway>, req: Req, path: &str) -> Answer<Reply> {
    let upload = path == UPLOAD;
    let post = matches!(path, RPC | SESSIONS | RENEW | UPLOAD);
    let stream = matches!(path, TERMINAL | ARTIFACTS);
    if req.uri().query().is_some()
        || req.uri().authority().is_some()
        || header(&req, "host")? != &g.cfg.origin[8..]
        || req.method().as_str() != (if post { "POST" } else { "GET" })
        || [
            "origin",
            "cookie",
            "content-encoding",
            "transfer-encoding",
            "expect",
            "sec-websocket-extensions",
            "sec-websocket-protocol",
            "proxy-authorization",
        ]
        .iter()
        .any(|k| req.headers().contains_key(*k))
        || (!stream && req.headers().contains_key("upgrade"))
    {
        return Err(Fault::Invalid);
    }
    let length = if post || req.headers().contains_key("content-length") {
        header(&req, "content-length")?
            .parse::<u64>()
            .map_err(|_| Fault::Invalid)?
    } else {
        0
    };
    if (!post && length != 0)
        || (post
            && header(&req, "content-type")?
                != if upload {
                    "application/octet-stream"
                } else {
                    "application/json"
                })
    {
        return Err(Fault::Invalid);
    }
    if path == DISCOVERY {
        if req.headers().contains_key("authorization") {
            return Err(Fault::Invalid);
        }
        return Ok(json_response(200, g.cfg.metadata()));
    }
    if !g.cfg.enabled() {
        return Err(Fault::Denied);
    }
    if header(&req, PREFIX).ok() != Some("1")
        || (path != CAPS && header(&req, BINDING).ok() != Some(g.cfg.installation.as_str()))
    {
        return Err(Fault::Version);
    }
    let bearer = header(&req, "authorization")
        .ok()
        .and_then(|v| v.strip_prefix("Bearer "))
        .ok_or(Fault::Login)?;
    let grant = g.authority.verify(bearer).await?;
    if stream {
        return super::streams::upgrade(g, req, grant, path == TERMINAL);
    }
    if upload {
        if length > MAX_UPLOAD + HEADER as u64 {
            return Err(Fault::TooLarge);
        }
        let _slot = g.uploads.try_acquire().map_err(|_| Fault::Throttled)?;
        return timeout(
            Duration::from_secs(grant.expires.saturating_sub(now()).min(600)),
            publish(&g, req.into_body(), length),
        )
        .await
        .map_err(|_| Fault::Uncertain)?;
    }
    if path == CAPS {
        return Ok(json_response(200, g.capabilities(grant.expires).await?));
    }
    let max = match path {
        RENEW => 256,
        SESSIONS => 16384,
        _ => FRAME - 1,
    };
    if length > max as u64 {
        return Err(Fault::TooLarge);
    }
    let _slot = if path != RENEW {
        Some(g.rpc.try_acquire().map_err(|_| Fault::Throttled)?)
    } else {
        None
    };
    let raw = timeout(BODY, Limited::new(req.into_body(), max).collect())
        .await
        .map_err(|_| Fault::Timeout)?
        .map_err(|_| Fault::Invalid)?
        .to_bytes();
    if raw.len() as u64 != length {
        return Err(Fault::Invalid);
    }
    if now() >= grant.expires || !g.cfg.enabled() {
        return Err(Fault::Login);
    }
    if path == RENEW {
        let renew: Renewal = serde_json::from_slice(&raw).map_err(|_| Fault::Invalid)?;
        g.streams.renew(renew.stream, grant)?;
        return Ok(json_response(200, json!({"expires":grant.expires})));
    }
    let call = Call::parse(&raw).map_err(|_| Fault::Invalid)?;
    if call.session() != (path == SESSIONS) {
        return Err(Fault::Invalid);
    }
    rpc(&g, &call, grant).await
}

async fn rpc(g: &Gateway, call: &Call, grant: Grant) -> Answer<Reply> {
    let issued = Instant::now();
    let raw = g.state.call(call).await.map_err(|error| {
        // A timeout after submission has an unknown outcome. Do not retry.
        if error.is::<tokio::time::error::Elapsed>() {
            eprintln!("event=upstream_timeout service=state");
        }
        Fault::Uncertain
    })?;
    let mut frame: Value = serde_json::from_slice(&raw).map_err(|_| Fault::Uncertain)?;
    if frame["version"] != reader::VERSION {
        return Err(Fault::Uncertain);
    }
    if let Some(error) = frame.get("error") {
        // Never forward database/adapter errors, paths, or request text.
        let error = error.as_str().unwrap_or("").to_ascii_lowercase();
        match &call.request {
            reader::Reader::Review(_) if error.starts_with("invalid deadline") => {
                return Err(Fault::InvalidDeadline);
            }
            reader::Reader::SaveSettings { .. } if error.contains("default_sender") => {
                return Err(Fault::InvalidSender);
            }
            _ => {}
        }
        return Err(
            if [
                "changed",
                "refresh",
                "stale",
                "revision",
                "different",
                "conflict",
            ]
            .iter()
            .any(|s| error.contains(s))
            {
                Fault::Conflict
            } else {
                Fault::Rejected
            },
        );
    }
    if frame.get("result").is_none() {
        return Err(Fault::Uncertain);
    }
    if call.opens()
        && let Some(ticket) = frame["result"].get("ticket")
    {
        let inner = serde_json::from_value(ticket.clone()).map_err(|_| Fault::Uncertain)?;
        frame["result"]["ticket"] = json!(g.streams.issue(inner, grant, issued)?);
        return Ok(json_response(200, frame));
    }
    Ok(Response::builder()
        .header("content-type", "application/json")
        .body(Full::new(Bytes::from(raw)))
        .unwrap())
}

// Content-Length includes the small JSON header and newline. The internal
// commit marker only follows a verified HTTP end-of-body. No half-close needed.
async fn publish(g: &Gateway, mut body: Incoming, length: u64) -> Answer<Reply> {
    let mut prefix = Vec::new();
    let mut file = None;
    let mut conn = None;
    let mut digest = Sha256::new();
    let mut remaining = length;
    while let Some(next) = timeout(Duration::from_secs(30), body.frame())
        .await
        .map_err(|_| Fault::Timeout)?
    {
        let bytes = next
            .map_err(|_| Fault::Invalid)?
            .into_data()
            .map_err(|_| Fault::Invalid)?;
        let mut data = bytes.as_ref();
        if file.is_none() {
            let found = data.iter().position(|&b| b == b'\n');
            let take = found.map_or(data.len(), |i| i + 1);
            if prefix.len() + take > HEADER {
                return Err(Fault::TooLarge);
            }
            prefix.extend_from_slice(&data[..take]);
            if found.is_none() {
                continue;
            }
            let upload: Publication =
                serde_json::from_slice(&prefix).map_err(|_| Fault::Invalid)?;
            upload.validate().map_err(|_| Fault::Invalid)?;
            if upload.file.size + prefix.len() as u64 != length {
                return Err(Fault::Invalid);
            }
            remaining = upload.file.size;
            file = Some(upload);
            let mut socket = g.files.connect().await.map_err(|_| Fault::Unavailable)?;
            socket
                .write_all(&prefix)
                .await
                .map_err(|_| Fault::Unavailable)?;
            conn = Some(socket);
            data = &data[take..];
        }
        remaining = remaining
            .checked_sub(data.len() as u64)
            .ok_or(Fault::Invalid)?;
        if !g.cfg.enabled() {
            return Err(Fault::Denied);
        }
        for chunk in data.chunks(CHUNK) {
            digest.update(chunk);
            timeout(
                Duration::from_secs(30),
                conn.as_mut().unwrap().write_all(chunk),
            )
            .await
            .map_err(|_| Fault::Timeout)?
            .map_err(|_| Fault::Unavailable)?;
        }
    }
    let mut socket = conn.ok_or(Fault::Invalid)?;
    let file = file.ok_or(Fault::Invalid)?;
    if remaining != 0 || format!("{:x}", digest.finalize()) != file.file.sha256 {
        return Err(Fault::Invalid);
    }
    if !g.cfg.enabled() {
        return Err(Fault::Denied);
    }
    socket
        .write_all(COMMIT)
        .await
        .map_err(|_| Fault::Uncertain)?;
    let ack = timeout(
        Duration::from_secs(30),
        line(&mut BufReader::new(socket), HEADER),
    )
    .await
    .map_err(|_| Fault::Uncertain)?
    .map_err(|_| Fault::Uncertain)?;
    let receipt: Receipt = serde_json::from_slice(&ack).map_err(|_| Fault::Uncertain)?;
    receipt.check(&file).map_err(|_| Fault::Uncertain)?;
    eprintln!("event=upload bytes={}", receipt.size);
    Ok(json_response(200, receipt))
}
