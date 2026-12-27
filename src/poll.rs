use anyhow::{Context, Result};
use chrono::NaiveDate;
pub fn parse_date(date: &str) -> Result<NaiveDate> {
    NaiveDate::parse_from_str(date, "%Y-%m-%d")
        .ok()
        .filter(|d| date.len() == 10 && d.to_string() == date)
        .context("expected a date in YYYY-MM-DD format")
}

#[derive(Clone, Copy, PartialEq, Eq, serde::Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct MailSync {
    pub checked_at: i64,
    pub last_success: Option<i64>,
    pub ok: bool,
    pub interval_seconds: u64,
}
