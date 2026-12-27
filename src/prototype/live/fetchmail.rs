//! Only a fixed set of poll results may enter reader snapshots. The Fetchmail
//! log, user names, addresses, protocol replies and free text stay upstream.
use anyhow::{Result, ensure};
use postgres::Client;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::sync::{Arc, Mutex};

#[derive(Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum Failure {
    Authentication,
    Connection,
    Protocol,
    Configuration,
    Io,
    Busy,
    Delivery,
    Dns,
    Limit,
    Query,
    Incomplete,
}

#[derive(Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum Problem {
    Log,
    Accounts,
    Unavailable,
}

#[derive(Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Account {
    host: String,
    checked_at: Option<i64>,
    last_success: Option<i64>,
    failure: Option<Failure>,
}

#[derive(Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Report {
    interval_seconds: u32,
    accounts: Vec<Account>,
    problem: Option<Problem>,
}

impl Report {
    fn healthy_at(&self, now: i64) -> bool {
        let tolerance = 2 * i64::from(self.interval_seconds) + 60;
        self.problem.is_none()
            && !self.accounts.is_empty()
            && self.accounts.iter().all(|row| {
                row.failure.is_none()
                    && row
                        .checked_at
                        .is_some_and(|t| (-60..=tolerance).contains(&now.saturating_sub(t)))
            })
    }

    fn valid(&self) -> bool {
        let mut hosts = BTreeSet::new();
        (1..=86400).contains(&self.interval_seconds)
            && (1..=32).contains(&self.accounts.len())
            && self.accounts.iter().all(|row| {
                let name = &row.host;
                name.len() <= 253
                    && name.contains('.')
                    && name.split('.').all(|part| {
                        (1..=63).contains(&part.len())
                            && !part.starts_with('-')
                            && !part.ends_with('-')
                            && part
                                .bytes()
                                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
                    })
                    && hosts.insert(name)
                    && row.checked_at.is_none_or(|t| t > 0)
                    && row
                        .last_success
                        .is_none_or(|t| t > 0 && Some(t) <= row.checked_at)
                    && if row.failure.is_none() {
                        row.last_success == row.checked_at
                    } else {
                        row.checked_at.is_some()
                    }
            })
    }
}

#[derive(Clone, Default)]
pub(in crate::prototype) struct Monitor(Arc<Mutex<Option<Report>>>);

impl Monitor {
    pub(super) fn record(&self, db: &mut Client, report: Option<Report>) -> Result<Value> {
        let mut last = self.0.lock().unwrap();
        let next = match report {
            Some(data) => {
                ensure!(data.valid(), "Invalid Fetchmail results");
                data
            }
            None => {
                // Preserve the most recent observations during a monitoring outage.
                let mut missing = last.clone().unwrap_or(Report {
                    accounts: Vec::new(),
                    interval_seconds: 0,
                    problem: None,
                });
                missing.problem = Some(Problem::Unavailable);
                missing
            }
        };
        if last.as_ref() != Some(&next) {
            db.execute("UPDATE pilot.changes SET generation=generation+1", &[])?;
            *last = Some(next);
        }
        Ok(json!(true))
    }

    pub(super) fn describe(&self, live: &mut Value) {
        if let Some(report) = self.0.lock().unwrap().as_ref() {
            live["fetchmail"] = json!(report);
            let now = chrono::DateTime::<chrono::Utc>::from(std::time::SystemTime::now());
            live["fetchmail"]["ok"] = json!(report.healthy_at(now.timestamp()));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stale_failed_and_absent_polls_degrade_cli_status_without_another_event() {
        let mut report: Report = serde_json::from_value(json!({
            "interval_seconds":90, "problem":null,
            "accounts":[{"host":"mail.example.org","checked_at":100,"last_success":100}]
        }))
        .unwrap();
        assert!(report.healthy_at(340));
        assert!(!report.healthy_at(341));
        assert!(!report.healthy_at(39));
        report.problem = Some(Problem::Log);
        assert!(!report.healthy_at(120));
        report.problem = None;
        report.accounts[0].failure = Some(Failure::Dns);
        assert!(!report.healthy_at(120));
        report.accounts[0].failure = None;
        report.accounts[0].checked_at = None;
        assert!(!report.healthy_at(120));
    }

    #[test]
    fn only_distinct_hosts_and_consistent_outcomes_reach_the_reader() {
        let row = json!({"host":"mail.example.org","checked_at":100,"last_success":90,"failure":"delivery"});
        let report = |rows: Value| {
            serde_json::from_value::<Report>(
                json!({"accounts":rows,"interval_seconds":90,"problem":null}),
            )
            .is_ok_and(|v| v.valid())
        };
        assert!(report(json!([row])));
        assert!(!report(json!([row, row])));
        assert!(!report(json!([])));
        for (field, bad) in [
            ("detail", json!("private message")),
            ("host", json!("person@example.org")),
            ("host", json!("x.\nexample.org")),
            ("failure", json!("opaque reply")),
            ("failure", Value::Null),
            ("last_success", json!(150)),
            ("checked_at", Value::Null),
        ] {
            let mut input = row.clone();
            input[field] = bad;
            assert!(!report(json!([input])));
        }
    }
}
