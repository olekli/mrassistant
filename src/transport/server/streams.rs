//! Authority for an open stream is time limited. A fresh HTTPS request can
//! extend it. Neither bearer credentials nor controls are terminal input.
use super::{
    Fault, Gateway,
    api::{Reply, Req, header},
    auth::Grant,
};
use crate::protocol::*;
use anyhow::{Context, Result, bail, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use bytes::Bytes;
use futures_util::{SinkExt, StreamExt};
use http_body_util::Full;
use hyper_util::rt::TokioIo;
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::io::{AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::sync::mpsc;
use tokio::time::{interval, timeout};
use tokio_tungstenite::{
    WebSocketStream,
    tungstenite::{Message, handshake::server::create_response_with_body, protocol::Role},
};
use uuid::Uuid;

struct Ticket {
    inner: Uuid,
    fingerprint: [u8; 32],
    issued: Instant,
}
struct Lease {
    expires: u64,
    authorized: Instant,
}
impl Lease {
    fn new(grant: Grant) -> Self {
        Self {
            expires: grant.expires,
            authorized: Instant::now(),
        }
    }
    fn valid(&self) -> bool {
        self.expires > now() && self.authorized.elapsed() < WS_IDLE
    }
}

#[derive(Default)]
pub(super) struct Registry {
    tickets: Mutex<HashMap<Uuid, Ticket>>,
    active: Mutex<HashMap<Uuid, Lease>>,
}
impl Registry {
    pub fn issue(&self, inner: Uuid, grant: Grant, issued: Instant) -> Result<Uuid, Fault> {
        let mut tickets = self.tickets.lock().unwrap();
        tickets.retain(|_, t| t.issued.elapsed() < Duration::from_secs(30));
        if tickets.len() >= 64 {
            return Err(Fault::Throttled);
        }
        let outer = Uuid::new_v4();
        tickets.insert(
            outer,
            Ticket {
                inner,
                fingerprint: grant.fingerprint,
                issued,
            },
        );
        Ok(outer)
    }
    fn consume(&self, id: Uuid, grant: Grant) -> Result<Uuid> {
        let ticket = self
            .tickets
            .lock()
            .unwrap()
            .remove(&id)
            .context("Expired ticket")?;
        ensure!(
            ticket.fingerprint == grant.fingerprint
                && grant.expires > now()
                && ticket.issued.elapsed() < Duration::from_secs(30),
            "Invalid ticket"
        );
        Ok(ticket.inner)
    }
    fn reserve(&self, grant: Grant) -> Result<Uuid, Fault> {
        let mut active = self.active.lock().unwrap();
        if active.len() >= 12 {
            return Err(Fault::Throttled);
        }
        let id = Uuid::new_v4();
        active.insert(id, Lease::new(grant));
        eprintln!("event=stream_open active={}", active.len());
        Ok(id)
    }
    pub fn renew(&self, id: Uuid, grant: Grant) -> Result<(), Fault> {
        // Only the pinned installation, issuer, client and owner reach this point.
        let mut active = self.active.lock().unwrap();
        let lease = active
            .get_mut(&id)
            .filter(|l| l.valid())
            .ok_or(Fault::Conflict)?;
        *lease = Lease::new(grant);
        Ok(())
    }
    fn valid(&self, id: Uuid) -> bool {
        self.active
            .lock()
            .unwrap()
            .get(&id)
            .is_some_and(Lease::valid)
    }
}

pub(super) fn upgrade(
    g: Arc<Gateway>,
    mut req: Req,
    grant: Grant,
    terminal: bool,
) -> Result<Reply, Fault> {
    if STANDARD
        .decode(header(&req, "sec-websocket-key")?)
        .map_err(|_| Fault::Invalid)?
        .len()
        != 16
    {
        return Err(Fault::Invalid);
    }
    for k in ["upgrade", "connection", "sec-websocket-version"] {
        header(&req, k)?;
    }
    let upgraded = hyper::upgrade::on(&mut req);
    let mut reply =
        create_response_with_body(&req, Full::<Bytes>::default).map_err(|_| Fault::Invalid)?;
    let id = g.streams.reserve(grant)?;
    reply
        .headers_mut()
        .insert(STREAM, id.to_string().parse().unwrap());
    tokio::spawn(async move {
        let started = Instant::now();
        let mut bytes = Traffic::default();
        let result = run(&g, upgraded, grant, id, terminal, &mut bytes).await;
        let mut active = g.streams.active.lock().unwrap();
        active.remove(&id);
        eprintln!(
            "event=disconnect kind={} duration={} reason={} active={} input={} output={}",
            if terminal { "terminal" } else { "artifacts" },
            started.elapsed().as_secs(),
            result.unwrap_or("interrupted"),
            active.len(),
            bytes.input,
            bytes.output
        );
    });
    Ok(reply)
}

#[derive(Default)]
struct Traffic {
    input: u64,
    output: u64,
}
type Out = mpsc::Sender<Bytes>;
type In = mpsc::Receiver<Bytes>;
async fn run(
    g: &Gateway,
    upgraded: hyper::upgrade::OnUpgrade,
    grant: Grant,
    id: Uuid,
    term: bool,
    bytes: &mut Traffic,
) -> Result<&'static str> {
    let io = TokioIo::new(timeout(BODY, upgraded).await??);
    let max = if term { 16_389 } else { 256 };
    let (mut send, mut receive) =
        WebSocketStream::from_raw_socket(io, Role::Server, Some(ws_config(max)))
            .await
            .split();
    let (output, mut outbound) = mpsc::channel::<Bytes>(4);
    let (inbound, input) = mpsc::channel::<Bytes>(4);
    let backend = async {
        if term {
            terminal(g, grant, input, output).await
        } else {
            download(g, input, output).await
        }
    };
    // Drive both directions independently. Cancelling either direction drops
    // both sockets. An incomplete frame is never resumed on another connection.
    let ws = async {
        let mut ping = interval(HEARTBEAT);
        let mut pong = Instant::now();
        let mut nonce = None;
        ping.tick().await;
        loop {
            let frame = tokio::select! {
                outgoing=outbound.recv()=>{
                    let data=outgoing.context("Backend closed")?;
                    bytes.output+=data.len() as u64;
                    Message::Binary(data)
                },
                _=ping.tick()=>{
                    ensure!(pong.elapsed()<WS_IDLE,"Heartbeat lost");
                    let bytes=Bytes::copy_from_slice(Uuid::new_v4().as_bytes());
                    nonce=Some(bytes.clone());
                    Message::Ping(bytes)
                }
                next=receive.next()=>match next.context("Peer closed")??{
                    Message::Pong(data) if nonce.as_ref()==Some(&data)=>{pong=Instant::now();nonce=None;continue}
                    Message::Pong(_)=>continue,
                    Message::Ping(data)=>Message::Pong(data),
                    Message::Close(_)=>return Ok::<_,anyhow::Error>("closed"),
                    Message::Binary(b)=>{
                        ensure!(!b.is_empty(),"Empty frame");
                        bytes.input+=b.len() as u64;
                        timeout(BODY,inbound.send(b)).await??;
                        continue
                    }
                    _=>bail!("Binary frames only"),
                }
            };
            timeout(Duration::from_secs(15), send.send(frame)).await??;
        }
    };
    let invalid = async {
        let mut poll = interval(Duration::from_millis(250));
        loop {
            poll.tick().await;
            if !g.streams.valid(id) || !g.cfg.enabled() {
                break;
            }
        }
    };
    tokio::select! {
        result=backend=>result.map(|_|"backend"),
        result=ws=>result,
        _=invalid=>Ok("authorization"),
    }
}

async fn terminal(g: &Gateway, grant: Grant, mut input: In, output: Out) -> Result<()> {
    let first = timeout(BODY, input.recv())
        .await?
        .context("Missing attach")?;
    let inner = g.streams.consume(Uuid::from_slice(&first)?, grant)?;
    let mut socket = g.manager.connect().await?;
    timeout(BODY, async {
        socket.write_all(format!("MRA1 {inner}").as_bytes()).await?;
        let mut ok = [0; 3];
        socket.read_exact(&mut ok).await?;
        ensure!(&ok == b"OK\n", "Attach denied");
        output.send(Bytes::from_static(b"OK\n")).await?;
        Ok::<_, anyhow::Error>(())
    })
    .await??;
    let (mut read, mut write) = tokio::io::split(socket);
    let events = async {
        while let Some(data) = input.recv().await {
            terminal_frame(&data)?;
            timeout(BODY, write.write_all(&data)).await??;
        }
        Ok(())
    };
    let screen = async {
        let mut chunk = [0; 16384];
        loop {
            let n = read.read(&mut chunk).await?;
            if n == 0 {
                break;
            }
            output.send(Bytes::copy_from_slice(&chunk[..n])).await?;
        }
        Ok(())
    };
    tokio::select! { result=events=>result, result=screen=>result }
}

async fn download(g: &Gateway, mut input: In, output: Out) -> Result<()> {
    let mut socket = BufReader::new(g.files.connect().await?);
    socket.write_all(b"ARTIFACTS\n").await?;
    let mut chunk = vec![0; CHUNK];
    loop {
        let offer = Offer::parse(&line(&mut socket, CHUNK).await?)?;
        let msg = Announcement {
            id: Uuid::new_v4(),
            offer,
        };
        let raw = serde_json::to_vec(&msg)?;
        ensure!(raw.len() <= CHUNK, "Oversized announcement");
        output.send(raw.into()).await?;
        let choice: Choice = serde_json::from_slice(
            &timeout(Duration::from_secs(120), input.recv())
                .await?
                .context("No choice")?,
        )?;
        ensure!(msg.id == choice.id, "Unexpected offer");
        if !choice.get {
            socket.write_all(b"skip\n").await?;
            continue;
        }
        socket.write_all(b"get\n").await?;
        let mut left = msg.offer.size;
        let mut hash = Sha256::new();
        while left > 0 {
            let n = timeout(
                Duration::from_secs(30),
                socket.read(&mut chunk[..left.min(CHUNK as u64) as usize]),
            )
            .await??;
            ensure!(n > 0, "Incomplete artifact");
            left -= n as u64;
            hash.update(&chunk[..n]);
            if left == 0 {
                ensure!(
                    format!("{:x}", hash.finalize_reset()) == msg.offer.sha256,
                    "Invalid artifact"
                )
            }
            output.send(Bytes::copy_from_slice(&chunk[..n])).await?;
        }
        eprintln!("event=artifact bytes={}", msg.offer.size);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn one_use_and_token_bound() {
        let g = Registry::default();
        let a = Grant {
            expires: now() + 120,
            fingerprint: [1; 32],
        };
        let b = Grant {
            expires: now() + 240,
            fingerprint: [2; 32],
        };
        let inner = Uuid::new_v4();
        let ticket = g.issue(inner, a, Instant::now()).unwrap();
        assert_ne!(ticket, inner);
        assert!(g.consume(ticket, b).is_err());
        let ticket = g.issue(inner, a, Instant::now()).unwrap();
        assert_eq!(g.consume(ticket, a).unwrap(), inner);
        assert!(g.consume(ticket, a).is_err());
        let ticket = g
            .issue(inner, a, Instant::now() - Duration::from_secs(31))
            .unwrap();
        assert!(g.consume(ticket, a).is_err());
        let stream = g.reserve(a).unwrap();
        assert!(g.renew(stream, b).is_ok());
        g.active.lock().unwrap().get_mut(&stream).unwrap().expires = now();
        assert!(g.renew(stream, b).is_err());
    }
}
