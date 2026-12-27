use super::*;
use axum::body::Body;
use std::sync::atomic::{AtomicUsize, Ordering};
use tower::ServiceExt;

const PILOT: &str = include_str!("../tests/fixtures/pilot.json");
const DOC: &str = include_str!("../tests/fixtures/document.json");
const A: &str = "A0000000000000000000000000000000";
const B: &str = "B0000000000000000000000000000000";
const OLD: &str = "C0000000000000000000000000000000";

fn config(root: &std::path::Path) -> String {
    for (name, key) in [
        ("a", A),
        ("b", B),
        ("old", OLD),
        ("provider", "upstream-synthetic-key"),
    ] {
        std::fs::write(root.join(name), key).unwrap();
    }
    let raw = include_str!("../deploy/policy.toml")
        .replace("/run/provider/api-key", "BASE/provider")
        .replace(
            "credential_file = \"/run/clients/mrassistant\"",
            "credential_file=\"BASE/a\"\nprevious_credential_file=\"BASE/old\"",
        );
    (raw.to_owned()
        + r#"
[applications.document]
credential_file="BASE/b"
models=["fixture-1"]
providers=["fixture"]
regions=["eu"]
max_in_flight=1
[applications.document.activities.mail_summary]
model="fixture-1"
provider="fixture"
region="eu"
effort="none"
max_output_tokens=20
[applications.document.activities.extract]
model="fixture-1"
provider="fixture"
region="eu"
effort="none"
max_output_tokens=300
"#)
    .replace("BASE", root.to_str().unwrap())
}

#[test]
fn fail_closed_policy_and_rates() {
    let dir = tempfile::tempdir().unwrap();
    let raw = config(dir.path());
    let policy = Policy::parse(&raw).unwrap();
    let price = &policy.prices["mistral-large-4-0"];
    assert_eq!(
        price.estimate(120, 64, 9),
        Some((56 * 700 + 64 * 70 + 9 * 2100) * 11 / 10)
    );
    assert_eq!(price.estimate(1, 2, 1), None);
    for s in [
        raw.replace("mistral-large-4-0", "mistral-large-latest"),
        raw.replace("mistral-large-4-0", "mistral-nano-1"),
        raw.replace("region = \"eu\"", "region = \"us\""),
        raw.replace("/b\"", "/a\""),
        raw.replace("max_in_flight=1", "max_in_flight=0"),
        raw.replace("model=\"fixture-1\"", "model=\"mistral-large-4-0\""),
        raw.replace("low", "unknown"),
        raw.replace(
            "max_output_tokens=20",
            "max_output_tokens=20\noutput=\"text\"",
        ),
        raw.replace(
            "max_output_tokens=20",
            "max_output_tokens=20\nbase_url=\"https://invalid.test\"",
        ),
        raw.replace("max_in_flight=1", "max_in_flight=1\nmax_in_flight=1"),
    ] {
        assert!(Policy::parse(&s).is_err());
    }
}

#[test]
fn strict_eligibility_requires_exact_operator_approval() {
    let dir = tempfile::tempdir().unwrap();
    let raw = config(dir.path());
    let approval = raw
        .lines()
        .find(|l| l.starts_with("gdpr_strict ="))
        .unwrap();
    let entry = approval
        .strip_prefix("gdpr_strict = [")
        .unwrap()
        .strip_suffix(']')
        .unwrap();
    let approved = |policy: &str| {
        let policy = Policy::parse(policy).unwrap();
        policy.applications["mrassistant"].activities["mail_summary"].gdpr_strict
    };
    assert!(approved(&raw));
    for replacement in [
        String::new(),
        "gdpr_strict = []".to_owned(),
        approval.replace("mistral-large-4-0", "mistral-medium-3-5"),
    ] {
        assert!(!approved(&raw.replace(approval, &replacement)));
    }
    for invalid in [
        approval.replace("mistral-large-4-0", "mistral-large-latest"),
        approval.replace("mistral-large-4-0", "fixture-1"),
        approval.replace("\"mistral\"", "\"fixture\""),
        approval.replace("\"eu\"", "\"us\""),
        approval.replace("region = \"eu\", ", ""),
        approval.replace("region =", "typo = true, region ="),
        format!("gdpr_strict = [{entry}, {entry}]"),
    ] {
        assert!(Policy::parse(&raw.replace(approval, &invalid)).is_err());
    }
    for field in ["gdpr_strict", "gdpr-strict"] {
        assert!(
            Policy::parse(&format!("{raw}\n{field}=true")).is_err(),
            "an individual activity must not self-approve"
        );
    }
}

struct Fake(Arc<AtomicUsize>);
#[async_trait::async_trait]
impl Backend for Fake {
    async fn dispatch(&self, r: &policy::Route, request: &Request) -> Completion {
        self.0.fetch_add(1, Ordering::SeqCst);
        let sample = if request.activity == "extract" {
            json!({"title":"Paper Birds","year":2024,"journal":null})
        } else {
            json!({"results":[{"index":0,"summary":"Friday"}]})
        };
        Completion {
            outcome: Ok(request.output.decode(&sample.to_string()).unwrap()),
            actual_model: Some(r.model.clone()),
            usage: None,
        }
    }
}

async fn send(app: &Router, auth: &str, body: &str) -> (Status, Value) {
    let builder = if body.is_empty() {
        Incoming::get("/v1/capabilities")
    } else {
        Incoming::post("/v1/infer")
    };
    let req = builder
        .header(AUTHORIZATION, format!("Bearer {auth}"))
        .header(CONTENT_TYPE, "application/json")
        .body(Body::from(body.to_owned()))
        .unwrap();
    let response = app.clone().oneshot(req).await.unwrap();
    let code = response.status();
    let bytes = to_bytes(response.into_body(), 65536).await.unwrap();
    let v = serde_json::from_slice(&bytes).unwrap();
    (code, v)
}

#[tokio::test]
async fn scoped_identity_no_caller_overrides_and_no_implicit_route() {
    let dir = tempfile::tempdir().unwrap();
    let policy = Policy::parse(&config(dir.path())).unwrap();
    let a = Arc::new(AtomicUsize::new(0));
    let b = Arc::new(AtomicUsize::new(0));
    let app = router(Service {
        policy,
        backends: [
            (
                Provider::Mistral,
                Box::new(Fake(a.clone())) as Box<dyn Backend>,
            ),
            (
                Provider::Fixture,
                Box::new(Fake(b.clone())) as Box<dyn Backend>,
            ),
        ]
        .into(),
    });
    assert_eq!(send(&app, "bad", PILOT).await.0, 401);
    assert_eq!(send(&app, A, DOC).await.0, 403);
    assert_eq!(
        send(&app, A, "").await.1["activities"]
            .as_object()
            .unwrap()
            .len(),
        7
    );
    assert!(
        send(&app, B, "").await.1["activities"]
            .get("reply_draft")
            .is_none()
    );
    for name in [
        "provider",
        "model",
        "application",
        "tools",
        "base_url",
        "storage",
        "credential",
        "region",
    ] {
        let mut v: Value = serde_json::from_str(PILOT).unwrap();
        v[name] = json!("override");
        assert_eq!(send(&app, A, &v.to_string()).await.0, 400);
    }
    assert_eq!(send(&app, A, &"x".repeat(BODY_LIMIT + 1)).await.0, 413);
    let strict = PILOT.replacen('{', r#"{"gdpr-strict":true,"#, 1);
    let duplicate = strict.replacen('{', r#"{"gdpr-strict":false,"#, 1);
    assert_eq!(send(&app, A, &duplicate).await.0, 400);
    assert_eq!(send(&app, B, &strict).await.0, 403);
    assert_eq!(a.load(Ordering::SeqCst) + b.load(Ordering::SeqCst), 0);
    for key in [A, OLD] {
        let (status, v) = send(&app, key, PILOT).await;
        assert_eq!(status, 200);
        assert_eq!(v["actual_model"], "mistral-large-4-0");
    }
    for body in [PILOT, DOC] {
        let (status, v) = send(&app, B, body).await;
        assert_eq!(status, 200);
        assert_eq!(v["actual_model"], "fixture-1");
    }
    assert_eq!(a.load(Ordering::SeqCst), 2);
    assert_eq!(b.load(Ordering::SeqCst), 2);
}
