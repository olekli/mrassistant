//! WSS framing stays outside the reader. A renewal always uses a separate
//! authenticated HTTPS request and can never be mistaken for terminal input.
use super::Session;
use crate::protocol::*;
use anyhow::{Context, Result, bail, ensure};
use bytes::Bytes;
use futures_util::{SinkExt, StreamExt};
use reqwest::Method;
use sha2::{Digest, Sha256};
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::io::{AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{TcpStream, UnixStream};
use tokio::sync::mpsc;
use tokio::time::{interval, timeout};
use tokio_rustls::{TlsConnector, client::TlsStream};
use tokio_tungstenite::{
    WebSocketStream, client_async_with_config,
    tungstenite::{Message, client::IntoClientRequest},
};
use url::Url;
use uuid::Uuid;

type Ws = WebSocketStream<TlsStream<TcpStream>>;
type Out = mpsc::Sender<Bytes>;
type In = mpsc::Receiver<Bytes>;

async fn connect(session: &Session, ticket: Option<Uuid>) -> Result<(Ws, Uuid)> {
    let (path, token) = match ticket {
        Some(id) => (TERMINAL, session.take_ticket(id)?),
        None => (ARTIFACTS, session.access().await?.0),
    };
    let site = Url::parse(&session.profile.origin)?;
    let host = site.host_str().context("missing host")?;
    let port = site.port_or_known_default().context("missing port")?;
    let name = rustls::pki_types::ServerName::try_from(host.to_string())?;
    let mut store = rustls::RootCertStore::empty();
    store.add_parsable_certificates(rustls_native_certs::load_native_certs().certs);
    ensure!(!store.is_empty(), "No trusted root certificates available");
    let tls = rustls::ClientConfig::builder_with_provider(Arc::new(
        rustls::crypto::aws_lc_rs::default_provider(),
    ))
    .with_safe_default_protocol_versions()?
    .with_root_certificates(store)
    .with_no_client_auth();
    let socket = TcpStream::connect((host, port)).await?;
    socket.set_nodelay(true)?;
    let socket = TlsConnector::from(Arc::new(tls))
        .connect(name, socket)
        .await?;
    let mut req = format!("wss://{}{path}", &session.profile.origin[8..]).into_client_request()?;
    req.headers_mut().insert(PREFIX, "1".parse()?);
    req.headers_mut()
        .insert(BINDING, session.profile.installation.parse()?);
    let mut bearer =
        tokio_tungstenite::tungstenite::http::HeaderValue::try_from(format!("Bearer {token}"))?;
    bearer.set_sensitive(true);
    req.headers_mut().insert("authorization", bearer);
    let (ws, reply) = client_async_with_config(req, socket, Some(ws_config(CHUNK))).await?;
    ensure!(
        !reply.headers().contains_key("sec-websocket-extensions")
            && !reply.headers().contains_key("sec-websocket-protocol"),
        "Unexpected stream extension"
    );
    let id = Uuid::parse_str(
        reply
            .headers()
            .get(STREAM)
            .context("Missing connection ID")?
            .to_str()?,
    )?;
    Ok((ws, id))
}

pub async fn run(session: &Session, mut local: UnixStream, terminal: bool) -> Result<()> {
    let ticket = if terminal {
        let mut hello = [0; 41];
        timeout(BODY, local.read_exact(&mut hello)).await??;
        ensure!(&hello[..5] == b"MRA1 ", "Wrong protocol");
        Some(Uuid::parse_str(std::str::from_utf8(&hello[5..])?)?)
    } else {
        None
    };
    let (ws, id) = timeout(Duration::from_secs(8), connect(session, ticket)).await??;
    let (mut send, mut incoming) = ws.split();
    let (output, mut outbound) = mpsc::channel::<Bytes>(4);
    let (inbound, input) = mpsc::channel::<Bytes>(4);
    let api = async {
        if let Some(ticket) = ticket {
            output
                .send(Bytes::copy_from_slice(ticket.as_bytes()))
                .await?;
            screen(local, input, output).await
        } else {
            artifacts(local, input, output).await
        }
    };
    let wire = async {
        let mut last = Instant::now();
        let mut tick = interval(HEARTBEAT);
        loop {
            let frame = tokio::select! {
                outgoing=outbound.recv()=>Message::Binary(outgoing.context("Stream closed")?),
                _=tick.tick()=>{
                    ensure!(last.elapsed()<WS_IDLE,"No heartbeat");
                    continue
                }
                next=incoming.next()=>{
                    let message=next.context("Stream closed")??;
                    last=Instant::now();
                    match message {
                        Message::Ping(data)=>Message::Pong(data),
                        Message::Pong(_)=>continue,
                        Message::Close(_)=>return Ok(()),
                        Message::Binary(b)=>{
                            ensure!(!b.is_empty(),"Invalid stream data");
                            timeout(Duration::from_secs(15),inbound.send(b)).await??;
                            continue
                        }
                        _=>bail!("Binary frames only"),
                    }
                }
            };
            timeout(BODY, send.send(frame)).await??;
        }
    };
    let renewal = async {
        loop {
            let (_, caps) = session.access().await?;
            let next = HEARTBEAT.min(Duration::from_secs(
                (caps.expires.saturating_sub(now()) / 3).max(1),
            ));
            tokio::time::sleep(next).await;
            let response = session
                .request(Method::POST, RENEW)
                .await?
                .json(&Renewal { stream: id })
                .timeout(BODY)
                .send()
                .await?;
            receive(response, 1024).await?;
        }
        #[allow(unreachable_code)]
        Ok::<(), anyhow::Error>(())
    };
    let stopped = async {
        while session.current() {
            tokio::time::sleep(Duration::from_millis(350)).await
        }
    };
    tokio::select! {r=wire=>r,r=api=>r,r=renewal=>r,_=stopped=>Ok(())}
}

async fn screen(mut local: UnixStream, mut input: In, output: Out) -> Result<()> {
    let first = timeout(Duration::from_secs(8), input.recv())
        .await?
        .context("Attach lost")?;
    ensure!(first == b"OK\n".as_slice(), "Attach rejected");
    local.write_all(&first).await?;
    let (mut read, mut write) = local.into_split();
    let keyboard = async {
        loop {
            let mut header = [0; 5];
            read.read_exact(&mut header).await?;
            let size = terminal_len(&header)?;
            let mut frame = vec![0; 5 + size];
            frame[..5].copy_from_slice(&header);
            read.read_exact(&mut frame[5..]).await?;
            terminal_frame(&frame)?;
            output.send(frame.into()).await?;
        }
        #[allow(unreachable_code)]
        Ok::<(), anyhow::Error>(())
    };
    let display = async {
        while let Some(data) = input.recv().await {
            ensure!(data.len() <= 16384, "Large screen frame");
            write.write_all(&data).await?;
        }
        Ok(())
    };
    tokio::select! {r=keyboard=>r,r=display=>r}
}

async fn artifacts(socket: UnixStream, mut input: In, output: Out) -> Result<()> {
    let (rx, mut writer) = socket.into_split();
    let mut reader = BufReader::new(rx);
    loop {
        let raw = tokio::select! {
            result=input.recv()=>result.context("Missing offer")?,
            _=reader.read_u8()=>bail!("No pending offer"),
        };
        let msg: Announcement = serde_json::from_slice(&raw)?;
        let mut header = serde_json::to_vec(&msg.offer)?;
        header.push(b'\n');
        Offer::parse(&header)?;
        writer.write_all(&header).await?;
        let answer = line(&mut reader, 6).await?;
        let get = match &answer[..] {
            b"get\n" => true,
            b"skip\n" => false,
            _ => bail!("Invalid mirror selection"),
        };
        output
            .send(serde_json::to_vec(&Choice { id: msg.id, get })?.into())
            .await?;
        if get {
            let mut left = msg.offer.size;
            let mut hash = Sha256::new();
            while left > 0 {
                let b = input.recv().await.context("Interrupted artifact")?;
                left = left
                    .checked_sub(b.len() as u64)
                    .context("Extra artifact bytes")?;
                hash.update(&b);
                if left == 0 {
                    ensure!(
                        format!("{:x}", hash.finalize_reset()) == msg.offer.sha256,
                        "Invalid artifact hash"
                    )
                }
                writer.write_all(&b).await?;
            }
        }
    }
}
