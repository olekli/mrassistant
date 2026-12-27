//! Single dispatch, no redirects, ambient proxies, automatic retries or
//! provider error strings. An unreadable completion might still be billable.
use crate::{Request, policy::Route, schema::Output};
use anyhow::Result;
use async_trait::async_trait;
use reqwest::{Client, StatusCode};
use serde::Serialize;
use serde_json::{Value, json};
use std::time::{Duration, SystemTime};

fn retry_seconds(value: &str, now: SystemTime) -> Option<u64> {
    let seconds = value.parse::<u64>().ok().or_else(|| {
        let until = httpdate::parse_http_date(value).ok()?;
        let delta = until.duration_since(now).unwrap_or_default();
        Some(delta.as_secs() + u64::from(delta.subsec_nanos() > 0))
    })?;
    Some(seconds.clamp(1, 86400))
}

#[derive(Clone, Copy, Serialize)]
pub struct Usage {
    pub input_tokens: u64,
    pub cached_input_tokens: Option<u64>,
    pub output_tokens: u64,
    pub reasoning_output_tokens: Option<u64>,
    pub cache_write_input_tokens: Option<u64>,
    pub total_tokens: u64,
}

impl Usage {
    fn parse(value: &Value) -> Option<Self> {
        let input_tokens = value["prompt_tokens"].as_u64()?;
        let output_tokens = value["completion_tokens"].as_u64()?;
        let cached_input_tokens = match value["prompt_tokens_details"].get("cached_tokens") {
            None | Some(Value::Null) => None,
            Some(n) => Some(n.as_u64()?),
        };
        let reasoning_output_tokens =
            match value["completion_tokens_details"].get("reasoning_tokens") {
                None | Some(Value::Null) => None,
                Some(n) => Some(n.as_u64()?),
            };
        let total_tokens = input_tokens.checked_add(output_tokens)?;
        if total_tokens > 10_000_000
            || cached_input_tokens.is_some_and(|n| n > input_tokens)
            || reasoning_output_tokens.is_some_and(|n| n > output_tokens)
            || value
                .get("total_tokens")
                .is_some_and(|v| v.as_u64() != Some(total_tokens))
        {
            return None;
        }
        Some(Self {
            input_tokens,
            cached_input_tokens,
            output_tokens,
            reasoning_output_tokens,
            cache_write_input_tokens: None,
            total_tokens,
        })
    }
}

pub struct Failure {
    pub status: StatusCode,
    pub code: &'static str,
    pub disposition: &'static str,
    pub retry_after: Option<u64>,
}

impl Failure {
    pub fn new(status: StatusCode, code: &'static str, disposition: &'static str) -> Self {
        Self {
            status,
            code,
            disposition,
            retry_after: None,
        }
    }

    pub fn local(status: StatusCode, code: &'static str) -> Self {
        Self::new(status, code, "not_dispatched")
    }
}

pub struct Completion {
    pub outcome: Result<Value, Failure>,
    pub actual_model: Option<String>,
    pub usage: Option<Usage>,
}

impl From<Failure> for Completion {
    fn from(error: Failure) -> Self {
        Self {
            outcome: Err(error),
            actual_model: None,
            usage: None,
        }
    }
}

#[async_trait]
pub trait Backend: Send + Sync {
    async fn dispatch(&self, route: &Route, request: &Request) -> Completion;
}

pub struct Mistral {
    client: Client,
    key: String,
    url: String,
}

impl Mistral {
    pub fn new(key: String) -> Result<Self> {
        let builder = Client::builder()
            .https_only(true)
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .http1_only()
            .pool_max_idle_per_host(0)
            .connect_timeout(Duration::from_secs(8))
            .timeout(Duration::from_secs(115));
        #[cfg(not(feature = "rehearsal"))]
        let url = "https://api.eu.mistral.ai/v1/chat/completions".to_owned();
        #[cfg(feature = "rehearsal")]
        let (url, builder) = {
            let port = std::env::var("REHEARSAL_PORT")?.parse::<u16>()?;
            let ca = std::fs::read(
                std::env::var_os("REHEARSAL_CA")
                    .ok_or_else(|| anyhow::anyhow!("missing test CA"))?,
            )?;
            (
                format!("https://127.0.0.1:{port}/v1/chat/completions"),
                builder
                    .tls_built_in_root_certs(false)
                    .add_root_certificate(reqwest::Certificate::from_pem(&ca)?),
            )
        };
        Ok(Self {
            client: builder.build()?,
            key,
            url,
        })
    }

    async fn single(&self, route: &Route, request: &Request) -> Result<Completion, Failure> {
        let format = match &request.output {
            Output::Text {} => json!({"type":"text"}),
            Output::JsonSchema { schema } => {
                json!({"type":"json_schema","json_schema":{"name":"result","strict":true,"schema":schema}})
            }
        };
        let body = json!({
            "model":route.model, "reasoning_effort":route.effort, "max_tokens":route.max_output_tokens,
            "messages":[{"role":"system","content":request.system},{"role":"user","content":request.input}],
            "response_format":format
        });
        let mut response = self
            .client
            .post(&self.url)
            .bearer_auth(&self.key)
            .json(&body)
            .send()
            .await
            .map_err(|error| {
                if error.is_connect() {
                    Failure::local(StatusCode::SERVICE_UNAVAILABLE, "unreachable")
                } else if error.is_timeout() {
                    Failure::new(StatusCode::GATEWAY_TIMEOUT, "timeout", "unknown")
                } else {
                    Failure::new(StatusCode::BAD_GATEWAY, "transport", "unknown")
                }
            })?;
        let status = response.status();
        if status == StatusCode::TOO_MANY_REQUESTS {
            let mut error = Failure::new(status, "rate_limit", "rejected");
            error.retry_after = response
                .headers()
                .get("retry-after")
                .and_then(|s| s.to_str().ok())
                .and_then(|s| retry_seconds(s, SystemTime::now()));
            return Err(error);
        }
        let unknown = || Failure::new(StatusCode::BAD_GATEWAY, "upstream", "unknown");
        if status != StatusCode::OK {
            return Err(match status.as_u16() {
                400 | 422 => Failure::new(StatusCode::BAD_GATEWAY, "schema_rejected", "rejected"),
                401 | 403 => Failure::new(StatusCode::BAD_GATEWAY, "provider_auth", "rejected"),
                404 => Failure::new(StatusCode::BAD_GATEWAY, "unavailable_model", "rejected"),
                413 => Failure::new(StatusCode::PAYLOAD_TOO_LARGE, "too_large", "rejected"),
                _ => unknown(),
            });
        }
        let mut data = Vec::new();
        while let Some(chunk) = response.chunk().await.map_err(|_| unknown())? {
            if data.len() + chunk.len() > 2 * 1024 * 1024 {
                return Err(unknown());
            }
            data.extend_from_slice(&chunk);
        }
        let response = serde_json::from_slice(&data).map_err(|_| unknown())?;
        Ok(completion(route, &request.output, &response))
    }
}

#[async_trait]
impl Backend for Mistral {
    async fn dispatch(&self, route: &Route, request: &Request) -> Completion {
        self.single(route, request)
            .await
            .unwrap_or_else(Completion::from)
    }
}

fn answer(response: &Value) -> Option<String> {
    let [choice] = response["choices"].as_array()?.as_slice() else {
        return None;
    };
    let message = &choice["message"];
    if choice["finish_reason"] != "stop"
        || message["role"] != "assistant"
        || !message["refusal"].is_null()
        || !message["function_call"].is_null()
        || !(message["tool_calls"].is_null()
            || message["tool_calls"].as_array().is_some_and(Vec::is_empty))
    {
        return None;
    }
    let content = &message["content"];
    if let Some(s) = content.as_str() {
        return Some(s.to_owned());
    }
    let mut result = String::new();
    for chunk in content.as_array()? {
        match chunk["type"].as_str()? {
            "thinking" => continue,
            "text" => result.push_str(chunk["text"].as_str()?),
            _ => return None,
        }
    }
    Some(result)
}

fn completion(route: &Route, output: &Output, response: &Value) -> Completion {
    let actual = response["model"].as_str();
    let outcome = if actual != Some(&route.model) {
        Err(Failure::new(
            StatusCode::BAD_GATEWAY,
            "model_mismatch",
            "invalid_output",
        ))
    } else {
        answer(response)
            .and_then(|s| output.decode(&s))
            .ok_or_else(|| {
                Failure::new(StatusCode::BAD_GATEWAY, "invalid_output", "invalid_output")
            })
    };
    Completion {
        outcome,
        // Never echo arbitrary identifiers supplied by an upstream.
        actual_model: actual
            .filter(|m| !crate::policy::efforts(m).is_empty())
            .map(str::to_owned),
        usage: Usage::parse(&response["usage"]),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn retry_after_supports_dates_and_seconds() {
        let at = SystemTime::UNIX_EPOCH + Duration::from_millis(1500);
        assert_eq!(retry_seconds("Thu, 01 Jan 1970 00:01:00 GMT", at), Some(59));
        assert_eq!(retry_seconds("0", at), Some(1));
        assert_eq!(retry_seconds("120", at), Some(120));
        assert_eq!(retry_seconds("999999", at), Some(86400));
        assert_eq!(retry_seconds("never", at), None);
    }
    #[test]
    fn breakdowns_are_subsets() {
        let mut v = json!({"prompt_tokens":120,"completion_tokens":9,"total_tokens":129,
            "prompt_tokens_details":{"cached_tokens":64},"completion_tokens_details":{"reasoning_tokens":8}});
        let u = Usage::parse(&v).unwrap();
        assert_eq!(u.total_tokens, 129);
        assert_eq!(u.reasoning_output_tokens, Some(8));
        assert_eq!(u.cached_input_tokens, Some(64));
        let sparse = Usage::parse(&json!({"prompt_tokens":12,"completion_tokens":8})).unwrap();
        assert_eq!(sparse.cached_input_tokens, None);
        assert_eq!(sparse.total_tokens, 20);
        v["total_tokens"] = json!(193);
        assert!(Usage::parse(&v).is_none());
        assert!(
            Usage::parse(&json!({"prompt_tokens":2,"completion_tokens":1,
            "prompt_tokens_details":{"cached_tokens":3}}))
            .is_none()
        );
    }
}
