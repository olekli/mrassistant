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
            |deadline\s*[:=]?\s*(?:clear|none)
            |(?:clear|remove)\s+(?:the\s+)?(?:deadline|time\s+limit)
            |(?:frist|deadline)\s+entfernen)\b
        |(?:\b(?:deadline|due(?:\s+date)?|by|until|bis(?:\s+zum)?|frist|fällig|spätestens)\b\s*[:=]?\s*|^)
         (?P<day>
             (?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4}|today|tomorrow|heute|morgen|übermorgen)\b
            |(?:(?P<number>\d{1,2})(?:st|nd|rd|th|\.)?|(?:the\s+)?end|ende)\s+(?:of\s+)?(?P<month>MONTHS)\b
             (?:\.?(?:,\s*|\s+)(?P<year>\d{4})\b)?\.?
         )";
    Regex::new(&pattern.replace("MONTHS", &MONTHS.concat().join("|"))).unwrap()
});

fn named_date(
    fields: &regex::Captures<'_>,
    today: impl FnOnce() -> Result<NaiveDate>,
) -> Result<NaiveDate> {
    let day = fields
        .name("number")
        .map(|n| n.as_str().parse::<u32>())
        .transpose()?;
    let name = fields["month"].to_lowercase();
    let month = MONTHS
        .iter()
        .position(|aliases| aliases.contains(&name.as_str()))
        .context("Invalid deadline month")? as u32
        + 1;
    let in_year = |year| match day {
        Some(day) => NaiveDate::from_ymd_opt(year, month, day),
        None => (28..=31)
            .rev()
            .find_map(|day| NaiveDate::from_ymd_opt(year, month, day)),
    };
    if let Some(year) = fields.name("year") {
        let year = year.as_str().parse().context("Invalid deadline year")?;
        return in_year(year).context("Invalid deadline");
    }

    // Missing years use the next occurrence including the local Apply day.
    // Leap days can be eight years apart across a non-leap century.
    let today = today()?;
    (today.year()..=today.year() + 8)
        .filter_map(in_year)
        .find(|date| *date >= today)
        .context("Invalid deadline")
}

fn directive(note: &str) -> Option<regex::Captures<'_>> {
    let note = note.trim();
    DIRECTIVE
        .captures_iter(note)
        .filter(|m| {
            m.name("day")
                .is_none_or(|day| day.start() > 0 || day.end() == note.len())
        })
        .last()
}

// For an existing task only an explicit direction provides date evidence.
// Resolve relative dates on the note's local day, including after a retry.
pub(in super::super::super) fn note_deadline(note: &str, written_on: &str) -> Option<String> {
    let fields = directive(note)?;
    if fields.name("clear").is_some() {
        return Some("clear".into());
    }
    resolve(&fields, || Ok(written_on.parse()?))
        .ok()
        .map(|d| d.to_string())
}

pub(super) fn initial(
    header: &str,
    timestamp: i64,
    instruction: Option<&str>,
    today: impl FnOnce() -> Result<NaiveDate>,
) -> Result<Option<String>> {
    // Only a standalone date or an explicit deadline cue should displace
    // the default. A date mentioned in the work description may be unrelated.
    let date = if let Some(fields) = directive(instruction.unwrap_or("")) {
        if fields.name("clear").is_some() {
            return Ok(None);
        }
        resolve(&fields, today)?
    } else {
        crate::triage_decision::source_date(Some(header), timestamp)?
            .checked_add_days(Days::new(3))
            .context("Deadline out of range")?
    };
    ensure!((1..=9999).contains(&date.year()), "Deadline out of range");
    Ok(Some(date.to_string()))
}

fn resolve(
    fields: &regex::Captures<'_>,
    today: impl FnOnce() -> Result<NaiveDate>,
) -> Result<NaiveDate> {
    let day = fields["day"].to_lowercase();
    Ok(match day.as_str() {
        _ if fields.name("month").is_some() => named_date(fields, today)?,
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
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn existing_tasks_use_the_day_of_the_note_and_have_no_default() {
        let day = |text| note_deadline(text, "2026-12-31");
        assert_eq!(day("By tomorrow").as_deref(), Some("2027-01-01"));
        assert_eq!(
            day("Finish by the end of January 2027").as_deref(),
            Some("2027-01-31")
        );
        assert_eq!(day("Bis Ende Februar 2028").as_deref(), Some("2028-02-29"));
        assert_eq!(day("Frist entfernen").as_deref(), Some("clear"));
        assert_eq!(day("Verify documents"), None);
        assert_eq!(day("Due 31 Feb"), None);
    }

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
            "Remove the time limit",
            "Frist entfernen",
            "Clear the deadline",
        ] {
            assert_eq!(note_deadline(text, "2026-12-31").as_deref(), Some("clear"));
            assert_eq!(resolve(text).unwrap(), None, "{text}");
        }
        assert_eq!(
            note_deadline("no deadline, actually due 2027-01-01", "2026-12-31").as_deref(),
            Some("2027-01-01")
        );
        assert!(resolve("Deadline 2027-02-29").is_err());
    }
}
