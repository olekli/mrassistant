mod policy;
mod provider;
mod schema;

use anyhow::Result;
use axum::{
    Json, Router,
    body::to_bytes,
    extract::{Request as Incoming, State},
    http::{
        HeaderMap, StatusCode as Status,
        header::{AUTHORIZATION, CONTENT_TYPE},
    },
    response::{IntoResponse, Response},
    routing::{get, post},
};
use hyper::server::conn::http1;
use hyper_util::{
    rt::{TokioIo, TokioTimer},
    service::TowerToHyperService,
};
use policy::{Application, Policy, Provider};
use provider::{Backend, Completion, Failure, Mistral};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::{net::TcpListener, sync::Semaphore, time::timeout};
use tokio_rustls::{
    TlsAcceptor,
    rustls::{
        ServerConfig,
        pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject},
    },
};
use uuid::Uuid;

const BODY_LIMIT: usize = 512 * 1024;
const CONNECTIONS: u32 = 64;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    attempt_id: Uuid,
    activity: String,
    #[serde(default, rename = "gdpr-strict")]
    gdpr_strict: bool,
    system: String,
    input: String,
    output: schema::Output,
}

struct Service {
    policy: Policy,
    backends: std::collections::HashMap<Provider, Box<dyn Backend>>,
}

impl Service {
    fn auth(&self, headers: &HeaderMap) -> Option<(&str, &Application)> {
        let mut keys = headers.get_all(AUTHORIZATION).iter();
        let token = keys.next()?.as_bytes().strip_prefix(b"Bearer ")?;
        if keys.next().is_some() {
            return None;
        }
        self.policy.authenticate(token)
    }
}

fn reply(status: Status, value: Value) -> Response {
    (status, [("cache-control", "no-store")], Json(value)).into_response()
}

fn denied(status: Status, code: &str, id: Option<Uuid>) -> Response {
    reply(
        status,
        json!({"attempt_id":id,"disposition":"not_dispatched","error":code}),
    )
}

async fn capabilities(State(service): State<Arc<Service>>, headers: HeaderMap) -> Response {
    let Some((_, app)) = service.auth(&headers) else {
        return denied(Status::UNAUTHORIZED, "unauthorized", None);
    };
    reply(
        Status::OK,
        json!({"version":1,"policy_revision":service.policy.revision,
        "max_request_bytes":BODY_LIMIT,"activities":app.activities}),
    )
}

async fn infer(State(service): State<Arc<Service>>, req: Incoming) -> Response {
    let Some((application, app)) = service.auth(req.headers()) else {
        return denied(Status::UNAUTHORIZED, "unauthorized", None);
    };
    if req
        .headers()
        .get(CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .is_none_or(|v| v.split(';').next() != Some("application/json"))
    {
        return denied(Status::BAD_REQUEST, "content_type", None);
    }
    let Ok(Ok(bytes)) = timeout(
        Duration::from_secs(8),
        to_bytes(req.into_body(), BODY_LIMIT),
    )
    .await
    else {
        return denied(Status::PAYLOAD_TOO_LARGE, "too_large", None);
    };
    // Serde also accepts positional arrays for structs. Policy flags must be named.
    if !bytes.trim_ascii_start().starts_with(b"{") {
        return denied(Status::BAD_REQUEST, "bad_request", None);
    }
    let Ok(request) = serde_json::from_slice::<Request>(&bytes) else {
        return denied(Status::BAD_REQUEST, "bad_request", None);
    };
    let id = Some(request.attempt_id);
    if request.attempt_id.get_version_num() != 4
        || request.attempt_id.get_variant() != uuid::Variant::RFC4122
        || request.system.trim().is_empty()
        || request.input.trim().is_empty()
        || !request.output.valid()
    {
        return denied(Status::BAD_REQUEST, "bad_request", id);
    }
    if request.system.len() > 16384 || request.input.len() > 384 * 1024 {
        return denied(Status::PAYLOAD_TOO_LARGE, "too_large", id);
    }
    let Some(route) = app
        .activities
        .get(&request.activity)
        .filter(|r| !r.disabled && r.output == request.output.format())
        .filter(|r| !request.gdpr_strict || r.gdpr_strict)
    else {
        return denied(Status::FORBIDDEN, "denied", id);
    };
    let Ok(_slot) = app.slots.try_acquire() else {
        return denied(Status::TOO_MANY_REQUESTS, "capacity", id);
    };
    let Some(backend) = service.backends.get(&route.provider) else {
        return denied(Status::SERVICE_UNAVAILABLE, "unavailable", id);
    };
    let start = Instant::now();
    let Completion {
        outcome,
        actual_model,
        usage,
    } = timeout(Duration::from_secs(120), backend.dispatch(route, &request))
        .await
        .unwrap_or_else(|_| Failure::new(Status::GATEWAY_TIMEOUT, "timeout", "unknown").into());
    let cost = actual_model
        .as_ref()
        .and_then(|model| service.policy.prices.get(model))
        .zip(usage)
        // An omitted cache breakdown stays null on the wire. The estimate
        // only discounts tokens the upstream explicitly reported as cached.
        .and_then(|(p, u)| {
            p.estimate(
                u.input_tokens,
                u.cached_input_tokens.unwrap_or(0),
                u.output_tokens,
            )
        });
    let (status, disposition, error, retry, result) = match outcome {
        Ok(v) => (Status::OK, "completed", None, None, v),
        Err(e) => (
            e.status,
            e.disposition,
            Some(e.code),
            e.retry_after,
            Value::Null,
        ),
    };
    let elapsed = start.elapsed().as_millis();
    // Only allowlisted identifiers and counters, even for rejected output.
    eprintln!(
        "{}",
        json!({"app":application,"activity":request.activity,"provider":route.provider,
        "model":route.model,"status":status.as_u16(),"elapsed_ms":elapsed,
        "error":error,"tokens":usage.map(|u|u.total_tokens)})
    );
    reply(
        status,
        json!({"attempt_id":id,"disposition":disposition,"error":error,"retry_after":retry,
        "route":route,"policy_revision":service.policy.revision,"actual_model":actual_model,
        "usage":usage,"elapsed_ms":elapsed,"estimated_cost_nanos":cost,
        "price_revision":cost.map(|_|&service.policy.price_revision),"result":result}),
    )
}

fn router(service: Service) -> Router {
    Router::new()
        .route("/health", get(|| async { Status::OK }))
        .route("/ready", get(|| async { Status::OK }))
        .route("/v1/capabilities", get(capabilities))
        .route("/v1/infer", post(infer))
        .with_state(Arc::new(service))
}

#[tokio::main(worker_threads = 2)]
async fn main() {
    // Panic messages and parser errors can contain source data or credentials.
    std::panic::set_hook(Box::new(|_| eprintln!("broker internal error")));
    if run().await.is_err() {
        eprintln!("Broker unavailable. Check policy, credentials, certificate and listen address.");
        std::process::exit(1);
    }
}

async fn run() -> Result<()> {
    tokio_rustls::rustls::crypto::aws_lc_rs::default_provider()
        .install_default()
        .map_err(|_| anyhow::anyhow!("TLS provider"))?;
    let mut args = std::env::args_os().skip(1);
    let path = args.next().ok_or_else(|| anyhow::anyhow!("policy"))?;
    // The test harness must never exercise a production build by accident.
    let check = match args.next() {
        None if !cfg!(feature = "rehearsal") => false,
        Some(flag) if flag == "--rehearsal" && cfg!(feature = "rehearsal") => false,
        Some(flag) if flag == "--check" => true,
        _ => anyhow::bail!("unsupported arguments"),
    };
    anyhow::ensure!(args.next().is_none(), "unsupported arguments");
    let policy = Policy::parse(&std::fs::read_to_string(path)?)?;
    let key = policy::secret(&policy.mistral_key_file)?;
    let certs =
        CertificateDer::pem_file_iter(&policy.certificate_file)?.collect::<Result<Vec<_>, _>>()?;
    let private = PrivateKeyDer::from_pem_file(&policy.private_key_file)?;
    let tls = TlsAcceptor::from(Arc::new(
        ServerConfig::builder_with_provider(
            tokio_rustls::rustls::crypto::aws_lc_rs::default_provider().into(),
        )
        .with_safe_default_protocol_versions()?
        .with_no_client_auth()
        .with_single_cert(certs, private)?,
    ));
    let address = policy.listen;
    #[cfg(feature = "rehearsal")]
    anyhow::ensure!(
        address.ip().is_loopback(),
        "rehearsal listens on loopback only"
    );
    let app = router(Service {
        policy,
        backends: [(
            Provider::Mistral,
            Box::new(Mistral::new(key)?) as Box<dyn Backend>,
        )]
        .into(),
    });
    if check {
        return Ok(());
    }
    let listener = TcpListener::bind(address).await?;
    let slots = Arc::new(Semaphore::new(CONNECTIONS as usize));
    let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?;
    loop {
        let (socket, _) = tokio::select! {
            _ = term.recv()=>break,
            _ = tokio::signal::ctrl_c()=>break,
            s = listener.accept()=>s?,
        };
        let Ok(permit) = slots.clone().try_acquire_owned() else {
            continue;
        };
        let acceptor = tls.clone();
        let router = app.clone();
        tokio::spawn(async move {
            let _slot = permit;
            let Ok(Ok(stream)) = timeout(Duration::from_secs(5), acceptor.accept(socket)).await
            else {
                return;
            };
            let _ = timeout(
                Duration::from_secs(138),
                http1::Builder::new()
                    .keep_alive(false)
                    .max_buf_size(32768)
                    .timer(TokioTimer::new())
                    .header_read_timeout(Duration::from_secs(5))
                    .serve_connection(TokioIo::new(stream), TowerToHyperService::new(router)),
            )
            .await;
        });
    }
    drop(listener);
    let _drain = slots.acquire_many(CONNECTIONS).await?;
    Ok(())
}

#[cfg(test)]
mod tests;
