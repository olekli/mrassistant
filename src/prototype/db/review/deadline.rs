//! Resolve clear user directions at Apply, before the next task update.
//! Free-form notes are retained in full for the normal update workflow.
use anyhow::{Context, Result, ensure};
use chrono::{Datelike, Days, NaiveDate};
use regex::Regex;
use std::sync::LazyLock;

// Whitelist month names so phrases like "by 3 colleagues" stay free text.
const MONTHS: [&[&str]; 12] = [
    &["jan", "january", "januar"],
    &["feb", "february", "februar"],
    &["mar", "march", "mär", "märz", "maerz", "mrz"],
    &["apr", "april"],
    &["may", "mai"],
    &["jun", "june", "juni"],
    &["jul", "july", "juli"],
    &["aug", "august"],
    &["sep", "sept", "september"],
    &["oct", "october", "okt", "oktober"],
    &["nov", "november"],
    &["dec", "december", "dez", "dezember"],
];

static DIRECTIVE: LazyLock<Regex> = LazyLock::new(|| {
    let pattern = r"(?ix)
        \b(?P<clear>(?:no|without)\s+(?:a\s+)?deadline
            |(?:keine|ohne)\s+(?:deadline|frist)
            |deadline\s*[:=]?\s*(?:clear|none))\b
        |(?:\b(?:deadline|due(?:\s+date)?|by|until|bis(?:\s+zum)?|frist|fällig|spätestens)\b\s*[:=]?\s*|^)
         (?P<day>
             (?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4}|today|tomorrow|heute|morgen|übermorgen)\b
            |(?P<number>\d{1,2})(?:st|nd|rd|th|\.)?\s+(?:of\s+)?(?P<month>MONTHS)\b
             (?:\.?(?:,\s*|\s+)(?P<year>\d{4})\b)?\.?
         )";
    Regex::new(&pattern.replace("MONTHS", &MONTHS.concat().join("|"))).unwrap()
});

fn named_date(
    fields: &regex::Captures<'_>,
    today: impl FnOnce() -> Result<NaiveDate>,
) -> Result<NaiveDate> {
    let day = fields["number"].parse().context("Invalid deadline")?;
    let name = fields["month"].to_lowercase();
    let month = MONTHS
        .iter()
        .position(|aliases| aliases.contains(&name.as_str()))
        .context("Invalid deadline month")? as u32
        + 1;
    if let Some(year) = fields.name("year") {
        let year = year.as_str().parse().context("Invalid deadline year")?;
        return NaiveDate::from_ymd_opt(year, month, day).context("Invalid deadline");
    }

    // Missing years use the next occurrence including the local Apply day.
    // Leap days can be eight years apart across a non-leap century.
    let today = today()?;
    (today.year()..=today.year() + 8)
        .filter_map(|year| NaiveDate::from_ymd_opt(year, month, day))
        .find(|date| *date >= today)
        .context("Invalid deadline")
}

pub(super) fn initial(
    header: &str,
    timestamp: i64,
    instruction: Option<&str>,
    today: impl FnOnce() -> Result<NaiveDate>,
) -> Result<Option<String>> {
    let note = instruction.unwrap_or("").trim();
    // Only a standalone date or an explicit deadline cue should displace
    // the default. A date mentioned in the work description may be unrelated.
    let directive = DIRECTIVE
        .captures_iter(note)
        .filter(|m| {
            m.name("day")
                .is_none_or(|day| day.start() > 0 || day.end() == note.len())
        })
        .last();
    let date = if let Some(fields) = directive {
        let Some(day) = fields.name("day") else {
            return Ok(None);
        };
        let day = day.as_str().to_lowercase();
        match day.as_str() {
            _ if fields.name("month").is_some() => named_date(&fields, today)?,
            "today" | "heute" => today()?,
            "tomorrow" | "morgen" => today()?
                .checked_add_days(Days::new(1))
                .context("Invalid deadline")?,
            "übermorgen" => today()?
                .checked_add_days(Days::new(2))
                .context("Invalid deadline")?,
            _ => NaiveDate::parse_from_str(
                &day,
                if day.contains('.') {
                    "%d.%m.%Y"
                } else {
                    "%Y-%m-%d"
                },
            )
            .context("Invalid deadline. Use YYYY-MM-DD or DD.MM.YYYY")?,
        }
    } else {
        crate::triage_decision::source_date(Some(header), timestamp)?
            .checked_add_days(Days::new(3))
            .context("Deadline out of range")?
    };
    ensure!((1..=9999).contains(&date.year()), "Deadline out of range");
    Ok(Some(date.to_string()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn uses_message_calendar_day_even_across_offset_weekend_and_year_boundaries() {
        let unused = || panic!("Default must not depend on review time");
        for (header, expected) in [
            ("Thu, 31 Dec 2026 23:30:00 -0500", "2027-01-03"),
            ("Fri, 27 Mar 2026 00:30:00 +0100", "2026-03-30"),
            ("Mon, 26 Feb 2024 12:00:00 +0000", "2024-02-29"),
            ("missing", "1970-01-04"),
        ] {
            for note in [
                None,
                Some("Check the invoice dated 2026-12-10"),
                Some("schedule 2027-02-01"),
                Some("Check the invoice dated 22nd Dec"),
                Some("22 December 2026 invoice"),
                Some("Ask for feedback by 3 colleagues"),
                Some("Wait until 2 decisions arrive"),
            ] {
                assert_eq!(
                    initial(header, 0, note, unused).unwrap().as_deref(),
                    Some(expected)
                );
            }
        }
    }

    #[test]
    fn named_dates_resolve_at_apply_without_waiting_for_a_task_update() {
        let resolve = |text| {
            initial("Mon, 21 Dec 2026 10:00:00 +0100", 0, Some(text), || {
                Ok("2026-12-21".parse()?)
            })
        };
        for text in [
            "Check invoice until 22nd Dec",
            "until 22nd Dec.",
            "deadline: 22 December",
            "22nd of DEC",
            "Bitte bis zum 22. Dez. erledigen",
            "by today, actually until 22 December",
            "no deadline, actually due 22 Dec",
        ] {
            assert_eq!(
                resolve(text).unwrap().as_deref(),
                Some("2026-12-22"),
                "{text}"
            );
        }
        for (text, expected) in [
            ("by 21st December", "2026-12-21"),
            ("until 1st Jan", "2027-01-01"),
            ("bis 3. März", "2027-03-03"),
            ("due 4th Sept.", "2027-09-04"),
            ("until 29 Feb", "2028-02-29"),
            ("until 22nd Dec, instead by 23rd December", "2026-12-23"),
        ] {
            assert_eq!(resolve(text).unwrap().as_deref(), Some(expected), "{text}");
        }
        assert_eq!(resolve("until 22nd Dec, no deadline").unwrap(), None);
        for text in ["until 31st April", "by 0 Dec", "until 29 Feb 2027"] {
            assert!(resolve(text).is_err(), "{text}");
        }
    }

    #[test]
    fn explicit_years_can_be_in_the_past_and_do_not_need_the_apply_day() {
        for text in [
            "until 22nd Dec. 2025",
            "due 22 December, 2025",
            "22. Dezember 2025",
            "until 2025-12-22",
        ] {
            let date = initial("", 0, Some(text), || panic!("year is explicit")).unwrap();
            assert_eq!(date.as_deref(), Some("2025-12-22"), "{text}");
        }
    }

    #[test]
    fn instructions_override_or_remove_the_default() {
        let resolve = |text| initial("", 0, Some(text), || Ok("2026-12-31".parse()?));
        for text in [
            "2027-01-01",
            "Due: 2027-01-01",
            "Bitte bis 1.1.2027 klären",
            "submit by tomorrow",
            "Deadline morgen",
            "Frist: 01.01.2027",
        ] {
            assert_eq!(
                resolve(text).unwrap().as_deref(),
                Some("2027-01-01"),
                "{text}"
            );
        }
        for text in [
            "no deadline",
            "keine Frist",
            "Send it without a deadline",
            "deadline clear",
        ] {
            assert_eq!(resolve(text).unwrap(), None, "{text}");
        }
        assert!(resolve("Deadline 2027-02-29").is_err());
    }
}
