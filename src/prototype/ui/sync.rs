//! Keep upstream polls, the primary IMAP pull, local scans and Seen writes distinct.
use super::*;
use crate::prototype::Status;
use serde_json::Value;

#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct Stamp {
    pub text: String,
    pub alert: bool,
    pub compact: Option<String>,
}

fn now() -> i64 {
    chrono::DateTime::<chrono::Utc>::from(std::time::SystemTime::now()).timestamp()
}

fn elapsed(seconds: i64) -> String {
    match seconds {
        ..0 => "unknown".into(),
        0..60 => "<1m ago".into(),
        60..3600 => format!("{}m ago", seconds / 60),
        3600..86400 => format!("{}h ago", seconds / 3600),
        _ => format!("{}d ago", seconds / 86400),
    }
}

fn overdue(report: &Value, current: i64) -> bool {
    let Some(last) = report["checked_at"].as_i64() else {
        return true;
    };
    let period = report["interval_seconds"].as_i64().unwrap_or(120).max(1);
    // Allow two poll intervals plus a minute for the adapter and reader.
    current.saturating_sub(last) > period.saturating_mul(2).saturating_add(60)
}

fn poll_issue(row: &Value, interval: i64, current: i64) -> Option<&'static str> {
    let Some(last) = row["checked_at"].as_i64() else {
        return Some("No poll recorded");
    };
    if last > current.saturating_add(60) {
        return Some("Check server clock");
    }
    if let Some(failure) = row["failure"].as_str() {
        return Some(match failure {
            "authentication" => "Authentication failed",
            "connection" => "Connection failed",
            "protocol" => "Protocol error",
            "dns" => "DNS lookup failed",
            "delivery" => "Delivery failed",
            "configuration" => "Configuration error",
            "busy" => "Mailbox busy",
            "io" => "I/O error",
            "limit" => "Fetch limit reached",
            "incomplete" => "Incomplete poll",
            _ => "Poll failed",
        });
    }
    (current.saturating_sub(last) > interval.saturating_mul(2).saturating_add(60))
        .then_some("Poll overdue")
}

fn fetch_alert(live: &Value, current: i64) -> bool {
    let Some(fetch) = live.get("fetchmail") else {
        return false;
    };
    let interval = fetch["interval_seconds"].as_i64().unwrap_or_default();
    fetch["ok"] == false
        || !fetch["problem"].is_null()
        || fetch["accounts"].as_array().is_none_or(|rows| {
            rows.is_empty()
                || rows
                    .iter()
                    .any(|row| poll_issue(row, interval, current).is_some())
        })
}

fn stamp(live: &Value, current: i64) -> Option<Stamp> {
    let (label, last, mut alert) = if let Some(report) = live.get("mail_sync") {
        (
            "Sync",
            report["last_success"].as_i64(),
            report["ok"] != true || overdue(report, current),
        )
    } else {
        // Earlier servers only know when the local Maildir was scanned. A
        // successful scan is never proof of a successful IMAP pull.
        let scan = live.get("mail_checked")?;
        let last = scan
            .as_str()
            .and_then(|s| chrono::DateTime::parse_from_rfc3339(s).ok())
            .map(|t| t.timestamp());
        (
            "Scan",
            last,
            live["problems"]["mail"] == true
                || last.is_some_and(|t| current.saturating_sub(t) > 300),
        )
    };
    let age = match last {
        Some(t) if t > current.saturating_add(60) => {
            alert = true;
            "clock?".into()
        }
        Some(t) if t > 0 => elapsed(current.saturating_sub(t).max(0)),
        _ => "never".into(),
    };
    alert |= live["offline"] == true;
    Some(Stamp {
        text: format!("{label} {age}"),
        alert,
        compact: fetch_alert(live, current)
            .then(|| format!("{label} {}", age.trim_end_matches(" ago"))),
    })
}

impl Status {
    // Older servers also report the IMAP retry queue as a service failure.
    // Keep the raw status for :sync and let the reader show the counts once.
    pub(super) fn reader_problem(&self) -> Option<&str> {
        let problem = self.problem.as_deref()?;
        if self.live.is_some()
            && let Some(prefix) = problem.strip_suffix("IMAP flag changes waiting for verification")
            && (prefix.is_empty() || prefix.trim().parse::<u64>().is_ok())
        {
            return None;
        }
        Some(problem)
    }
}

struct Counts {
    queued: u64,
    retrying: u64,
    skipped: u64,
}

impl Counts {
    fn read(live: &Value) -> Self {
        let count = |key: &str| live[key].as_u64().unwrap_or_default();
        let retrying = count("failed_flags");
        Self {
            queued: count("pending_flags").saturating_sub(retrying),
            retrying,
            skipped: count("blocked_flags"),
        }
    }

    fn summary(&self) -> String {
        [
            (self.queued, "queued"),
            (self.retrying, "retrying"),
            (self.skipped, "skipped"),
        ]
        .into_iter()
        .filter(|(count, _)| *count != 0)
        .map(|(count, label)| format!("{count} {label}"))
        .collect::<Vec<_>>()
        .join(" · ")
    }
}

impl App {
    pub(super) fn mail_stamp(&self) -> Option<Stamp> {
        let mut stamp = stamp(self.state.status.live.as_ref()?, now())?;
        stamp.alert |= self.disconnected;
        if stamp.alert {
            stamp.text.insert_str(0, "! ");
        }
        if let Some(short) = &mut stamp.compact {
            short.insert_str(0, if stamp.alert { "! Fetch !" } else { "! Fetch " });
            stamp.text.insert_str(0, "! Fetchmail  ");
            stamp.alert = true;
        }
        Some(stamp)
    }

    pub(super) fn has_sync_details(&self) -> bool {
        self.state
            .status
            .live
            .as_ref()
            .is_some_and(|s| s["blocked_flags"].is_number())
    }

    pub(super) fn sync_indicator(&self, width: usize) -> Option<String> {
        if !self.has_sync_details() {
            return None;
        }
        let live = self.state.status.live.as_ref()?;
        let mirror = &live["todoist"];
        let counts = Counts::read(live);
        if mirror.is_object()
            && (mirror["enabled"] == false
                || mirror["overdue"] == true
                || !mirror["problem"].is_null()
                || mirror["held"].as_u64().unwrap_or_default() > 0
                || mirror["reviews"].as_u64().unwrap_or_default() > 0)
        {
            let count = mirror["reviews"].as_u64().unwrap_or_default();
            let issue = if count > 0 {
                format!("{count} to review")
            } else if mirror["enabled"] == false {
                "paused".into()
            } else {
                "check sync".into()
            };
            let flags = counts.summary();
            let both = if flags.is_empty() {
                String::new()
            } else {
                format!("  IMAP · {flags}")
            };
            return [
                format!("Todoist · {issue}{both}   :sync"),
                "Todoist · :sync".into(),
                ":sync".into(),
            ]
            .into_iter()
            .find(|s| s.width() <= width);
        }
        let total = counts.queued + counts.retrying + counts.skipped;
        if total == 0 {
            return None;
        }
        [
            format!("IMAP · {}   :sync", counts.summary()),
            format!("IMAP {total}  :sync"),
            ":sync".to_owned(),
        ]
        .into_iter()
        .find(|label| label.width() <= width)
    }

    pub(super) fn show_sync(&mut self, dir: &Path) -> Result<()> {
        let response = call(dir, Request::SyncDetails)?;
        let lines = report(&response)?;
        let previous_scroll = match self.preview {
            Some(Preview::Sync {
                previous_scroll, ..
            }) => previous_scroll,
            _ => self.scroll,
        };
        self.input = None;
        self.scroll = 0;
        self.preview = Some(Preview::Sync {
            lines,
            previous_scroll,
        });
        Ok(())
    }
}

fn timestamp(value: &Value) -> String {
    value
        .as_str()
        .and_then(|s| chrono::DateTime::parse_from_rfc3339(s).ok())
        .map(|t| t.to_utc().format("%Y-%m-%d %H:%M UTC").to_string())
        .unwrap_or_else(|| "not recorded".into())
}

fn instant(value: &Value) -> String {
    value
        .as_i64()
        .and_then(|seconds| chrono::DateTime::from_timestamp(seconds, 0))
        .map(|t| t.format("%Y-%m-%d %H:%M:%S UTC").to_string())
        .unwrap_or_else(|| "not recorded".into())
}

fn fetch_report(lines: &mut Vec<Line<'static>>, live: &Value, current: i64) {
    let Some(fetch) = live.get("fetchmail") else {
        lines.push(
            "Upstream Fetchmail monitoring is not configured."
                .fg(theme::QUIET)
                .into(),
        );
        return;
    };
    lines.push(Line::default());
    lines.push("Fetchmail · Source accounts".fg(theme::LABEL).bold().into());
    if let Some(problem) = fetch["problem"].as_str() {
        let label = match problem {
            "accounts" => "Unexpected poll host. Check the monitored accounts.",
            "log" => "Cannot read the Fetchmail log. Showing previous results.",
            _ => "Monitor unavailable. Current poll results are unknown.",
        };
        lines.push(label.fg(theme::ERROR).into());
    }
    let interval = fetch["interval_seconds"].as_i64().unwrap_or_default();
    for row in fetch["accounts"].as_array().into_iter().flatten() {
        let name = clean(row["host"].as_str().unwrap_or("Unknown account"));
        let issue = poll_issue(row, interval, current);
        let mut line = Line::from(vec![name.fg(theme::KEY), "   ".into()]);
        if let Some(reason) = issue {
            line.push_span(reason.fg(theme::ERROR).bold());
            if row["checked_at"].is_number() {
                line.push_span(format!("   {}", instant(&row["checked_at"])));
            }
        } else if !fetch["problem"].is_null() {
            line.push_span("Last result OK".fg(theme::QUIET));
        } else {
            line.push_span("OK".fg(theme::QUIET));
        }
        lines.push(line);
        lines.push(format!("  Last success   {}", instant(&row["last_success"])).into());
    }
}

fn report(status: &Value) -> Result<Vec<Line<'static>>> {
    let live = &status["live"];
    let Some(rows) = live["flag_details"].as_array() else {
        anyhow::bail!("Mail sync details unavailable");
    };
    let counts = Counts::read(live);
    let mut lines = vec!["Mail sync · All contexts".fg(theme::LABEL).bold().into()];
    if let Some(report) = live.get("mail_sync") {
        lines.push(format!("Last IMAP sync      {}", instant(&report["last_success"])).into());
        if report["ok"] != true {
            lines.push(
                format!(
                    "Pull or indexing failed at {}",
                    instant(&report["checked_at"])
                )
                .fg(theme::ERROR)
                .into(),
            );
        }
        if overdue(report, now()) {
            lines.push(
                "IMAP sync report overdue. The mailbox may be out of date."
                    .fg(theme::ERROR)
                    .into(),
            );
        }
    } else {
        lines.push(
            "Last IMAP sync      unavailable on this server"
                .fg(theme::QUIET)
                .into(),
        );
    }
    lines.push(format!("Last archive scan   {}", timestamp(&live["mail_checked"])).into());
    lines.push(format!("Last flag check     {}", timestamp(&live["flags_checked"])).into());
    if let Some(problem) = status["problem"].as_str() {
        lines.push(clean(problem).fg(theme::ERROR).into());
    }
    fetch_report(&mut lines, live, now());
    let mirror = &live["todoist"];
    if mirror.is_object() {
        lines.push(Line::default());
        let state = if mirror["enabled"] == false {
            "Paused"
        } else if mirror["overdue"] == true {
            "Poll overdue"
        } else {
            "All contexts"
        };
        lines.push(format!("Todoist · {state}").fg(theme::LABEL).bold().into());
        lines.push(
            format!(
                "Last pull  {}    Last push  {}",
                timestamp(&mirror["last_pull"]),
                timestamp(&mirror["last_push"])
            )
            .into(),
        );
        lines.push(
            format!(
                "{} projects · {} sections · {} tasks · {} requests in 15 min",
                mirror["projects"], mirror["sections"], mirror["items"], mirror["requests_15m"]
            )
            .into(),
        );
        lines.push(
            format!(
                "{} queued · {} held · {} to review",
                mirror["pending"], mirror["held"], mirror["reviews"]
            )
            .into(),
        );
        for (field, title) in [
            ("oldest_pending", "Oldest pending"),
            ("paused_until", "Retry after"),
        ] {
            if mirror[field].is_string() {
                lines.push(format!("{title}  {}", timestamp(&mirror[field])).into());
            }
        }
        if let Some(reason) = mirror["problem"].as_str() {
            lines.push(clean(reason).fg(theme::ERROR).into());
        }
        for issue in mirror["warnings"].as_array().into_iter().flatten() {
            let examples = issue["examples"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|s| s.as_str())
                .map(clean)
                .collect::<Vec<_>>()
                .join(", ");
            let suffix = if examples.is_empty() {
                String::new()
            } else {
                format!(" · {examples}")
            };
            lines.push(
                format!(
                    "{} · {} × {}{suffix}",
                    clean(issue["context"].as_str().unwrap_or_default()),
                    issue["count"],
                    clean(issue["problem"].as_str().unwrap_or_default())
                )
                .fg(theme::WHEN)
                .into(),
            );
        }
        if mirror["reviews"].as_u64().unwrap_or_default() > 0 {
            lines.push(
                "Find /todoist in Task or Briefing and use :resolve."
                    .fg(theme::REQUEST)
                    .into(),
            );
        }
    }
    lines.push(Line::default());
    let summary = counts.summary();
    if summary.is_empty() {
        lines.push("No pending or skipped read/unread changes.".into());
        return Ok(lines);
    }
    lines.push(
        format!("Read/unread changes · {summary}")
            .fg(theme::KEY)
            .into(),
    );
    if counts.skipped > 0 {
        lines.push(
            "Skipped changes stay local. The message could not be identified uniquely on IMAP."
                .into(),
        );
        lines.push("No further attempts will be made for those messages.".into());
    }
    for row in rows {
        let field = |key: &str| clean(row[key].as_str().unwrap_or_default());
        let subject = field("subject");
        let contexts = row["contexts"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
            .map(clean)
            .collect::<Vec<_>>()
            .join(", ");
        let action = if row["seen"] == true {
            "Mark read"
        } else {
            "Mark unread"
        };
        let reason = match row["reason"].as_str() {
            Some("duplicate") => "Skipped · Duplicate Message-ID".into(),
            Some("missing") => "Skipped · Missing Message-ID".into(),
            _ => format!(
                "Verification failed · Next retry {}",
                timestamp(&row["retry_at"])
            ),
        };
        lines.push(Line::default());
        lines.push(Line::from(vec![
            format!("{action}   ").fg(theme::LABEL),
            if subject.is_empty() {
                "(no subject)".into()
            } else {
                subject.into()
            },
        ]));
        lines.push(
            format!("{contexts} · {} · UID {}", field("date"), row["uid"])
                .fg(theme::QUIET)
                .into(),
        );
        lines.push(reason.into());
    }
    let total = counts.retrying + counts.skipped;
    if (rows.len() as u64) < total {
        lines.push(
            format!(
                "Showing {} of {total} exceptions. Hidden mail is excluded.",
                rows.len()
            )
            .fg(theme::QUIET)
            .into(),
        );
    }
    Ok(lines)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::prototype::ui::display_tests::{reader, render_size};
    use serde_json::json;

    #[test]
    fn sync_age_tracks_success_instead_of_attempt_or_archive_scan() {
        let current = 1_800_000_000;
        let mut live = json!({
            "mail_checked": chrono::DateTime::from_timestamp(current, 0).unwrap().to_rfc3339(),
            "mail_sync":{"ok":false, "interval_seconds":120,
                "last_success":current-136, "checked_at":current},
        });
        let failed = stamp(&live, current).unwrap();
        assert_eq!(failed.text, "Sync 2m ago");
        assert!(failed.alert);
        live["mail_sync"]["ok"] = json!(true);
        live["mail_sync"]["last_success"] = json!(current);
        let fresh = stamp(&live, current).unwrap();
        assert_eq!(fresh.text, "Sync <1m ago");
        assert!(!fresh.alert);
        assert!(!stamp(&live, current + 300).unwrap().alert);
        assert!(stamp(&live, current + 301).unwrap().alert);
        assert_eq!(stamp(&live, current + 3600).unwrap().text, "Sync 1h ago");
        assert_eq!(stamp(&live, current + 86_400).unwrap().text, "Sync 1d ago");
        let future = stamp(&live, current - 240).unwrap();
        assert!(future.alert);
        assert_eq!(future.text, "Sync clock?");
        live["mail_sync"]["last_success"] = Value::Null;
        live["mail_sync"]["ok"] = json!(false);
        assert_eq!(stamp(&live, current).unwrap().text, "Sync never");
        live.as_object_mut().unwrap().remove("mail_sync");
        assert_eq!(stamp(&live, current).unwrap().text, "Scan <1m ago");
        assert!(stamp(&json!({}), current).is_none());
    }

    #[test]
    fn upstream_poll_alert_is_independent_of_fresh_imap_and_clears_on_recovery() {
        let mut app = reader();
        let t = now();
        let mut live = json!({
            "mail_sync":{"ok":true,"interval_seconds":120,"checked_at":t,"last_success":t},
            "fetchmail":{"interval_seconds":90, "problem":null, "accounts":[
                {"host":"a.example.org","checked_at":t,"last_success":t},
                {"host":"b.example.org","checked_at":t,"last_success":t-90,"failure":"authentication"}
            ]}
        });
        app.state.status.live = Some(live.clone());
        for (width, suffix) in [
            (42, "! Fetch Sync <1m "),
            (85, "! Fetchmail  Sync <1m ago "),
        ] {
            let frame = render_size(&app, width, 28);
            let row = frame
                .content()
                .chunks(usize::from(width))
                .next_back()
                .unwrap();
            let bar: String = row.iter().map(|c| c.symbol()).collect();
            assert!(bar.ends_with(suffix) && bar.contains("[Mail]"), "{bar}");
            assert!(
                row.iter()
                    .any(|c| c.symbol() == "!" && c.fg == theme::ERROR)
            );
        }
        live["fetchmail"]["accounts"][1]["failure"] = Value::Null;
        live["fetchmail"]["accounts"][1]["last_success"] = json!(t);
        assert!(!fetch_alert(&live, t + 240));
        assert!(fetch_alert(&live, t + 241));
        live["fetchmail"]["problem"] = json!("unavailable");
        assert!(fetch_alert(&live, t));
        live["fetchmail"]["problem"] = Value::Null;
        live["fetchmail"]["accounts"][1]["checked_at"] = Value::Null;
        assert!(fetch_alert(&live, t));
        live["mail_sync"]["ok"] = json!(false);
        app.state.status.live = Some(live);
        let both = app.mail_stamp().unwrap();
        assert_eq!(both.text, "! Fetchmail  ! Sync <1m ago");
    }

    #[test]
    fn bottom_bar_shows_one_clock_and_preserves_the_active_mode() {
        let mut app = reader();
        app.state.status.live = Some(json!({
            "mail_sync":{"ok":false,"interval_seconds":120,
                "checked_at":now(), "last_success":now()-125},
        }));
        for width in [38, 80, 155] {
            let frame = render_size(&app, width, 28);
            let row = frame
                .content()
                .chunks(usize::from(width))
                .next_back()
                .unwrap();
            let bar: String = row.iter().map(|c| c.symbol()).collect();
            assert!(
                bar.contains("[Mail]") && bar.ends_with("! Sync 2m ago "),
                "{bar}"
            );
            assert!(
                row.iter()
                    .any(|c| c.symbol() == "!" && c.fg == theme::ERROR)
            );
        }
        app.workspace = true;
        let frame = render_size(&app, 120, 28);
        let pane: String = frame.content().iter().map(|c| c.symbol()).collect();
        assert!(!pane.contains("Sync 2m ago"));
    }

    #[test]
    fn sync_view_labels_failed_pull_independently_of_flag_verification() {
        let status = json!({"live":{
            "flag_details":[], "mail_checked":"2026-12-27T09:00:00Z",
            "mail_sync":{"last_success":1_767_225_600,"checked_at":1_767_225_720,
                         "interval_seconds":120,"ok":false}
        }});
        let text = report(&status)
            .unwrap()
            .into_iter()
            .map(|line| line.to_string())
            .collect::<Vec<_>>()
            .join("\n");
        for value in [
            "Last IMAP sync      2026-01-01 00:00:00 UTC",
            "Pull or indexing failed at 2026-01-01 00:02:00 UTC",
            "Last archive scan   2026-12-27 09:00 UTC",
            "No pending or skipped",
        ] {
            assert!(text.contains(value), "{text}");
        }
    }

    #[test]
    fn legacy_flag_warning_does_not_override_the_quiet_counter_or_duplicate_in_briefing() {
        let mut app = reader();
        let warning = "IMAP flag changes waiting for verification";
        for (live, problem, indicator) in [
            (
                json!({"pending_flags": 2, "failed_flags": 2}),
                warning.to_owned(),
                "2 IMAP",
            ),
            (
                json!({"pending_flags": 2, "failed_flags": 2, "blocked_flags": 0}),
                format!("2 {warning}"),
                "IMAP · 2 retrying   :sync",
            ),
        ] {
            app.state.status.live = Some(live);
            app.state.status.problem = Some(problem.clone());
            assert!(!app.live_notice().contains(warning));
            for mode in [Mode::Mail, Mode::Briefing] {
                app.mode = mode;
                let screen = render_size(&app, 120, 32);
                let text: String = screen.content().iter().map(|c| c.symbol()).collect();
                assert!(!text.contains(warning));
                assert!(text.contains(indicator));
                assert_eq!(text.matches("IMAP").count(), 1);
            }
            assert_eq!(app.state.status.problem.as_deref(), Some(problem.as_str()));
        }
        app.state.status.problem = Some("Delayed · flags".into());
        assert_eq!(app.live_notice(), "Delayed · flags");
    }

    #[test]
    fn sync_report_separates_retries_and_skipped_changes_and_cleans_headers() {
        let status = json!({"live":{
        "blocked_flags":2, "pending_flags":1, "failed_flags":1,
        "flag_details":[
            {"subject":"First\nmail\u{1b}","contexts":["work","home"],"seen":true,
             "uid":42,"reason":"duplicate","date":"Monday"},
            {"subject":"","reason":"missing","uid":43,"seen":false},
            {"subject":"Other","reason":"verification","uid":44,"seen":false,
             "retry_at":"2026-12-21T12:52:30.303+01:00"}
        ]}});
        let lines = report(&status).unwrap();
        let text = lines
            .iter()
            .map(Line::to_string)
            .collect::<Vec<_>>()
            .join("\n");
        for expected in [
            "1 retrying · 2 skipped",
            "First mail",
            "work, home · Monday · UID 42",
            "Duplicate Message-ID",
            "Missing Message-ID",
            "Mark unread   (no subject)",
            "Next retry 2026-12-21 11:52 UTC",
        ] {
            assert!(text.contains(expected), "{text}");
        }
        assert!(!text.contains('\u{1b}'));
        assert_eq!(text.matches("Next retry").count(), 1);
    }
}
