//! Model updates can append steps to this task only. The operator's own
//! instructions grant each kind independently, never the correspondence.
use super::{Item, create};
use anyhow::{Context, Result, ensure};
use postgres::Transaction;
use regex::Regex;
use serde_json::json;
use std::{collections::HashSet, sync::LazyLock};
use uuid::Uuid;

static KIND: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?ix)\b(?:(?P<child>sub[\s-]?tasks?|teilaufgaben?|unteraufgaben?)
        |check[\s-]?list(?:s|e|en)?(?:[\s-]?(?:items?|punkte?|eintrag|einträge))?)\b",
    )
    .unwrap()
});
static CREATE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?ix)
        (?:^|\b(?:please|bitte|and|und|then|also|you|du)\s+)
        (?:(?:create|add|make|include|generate|use|give\s+me|erstelle?|lege?|füge?|ergänze?|mache?|verwende?|nutze?)\s+
          |(?:add|append|put)\b.+\b(?:to|on)\s+
          |(?:split|break|divide|turn|convert|organize|teile?|zerlege?|wandle?)\b.*\b(?:into|in|als)\s+)
        (?:(?:a|an|the|these|following|new|some|one|two|three|four|five|several|mir|bitte|noch|
               eine?|die|folgenden?|neuen?|zwei|drei|vier|fünf|mehrere|je|\d+)\s+)*$").unwrap()
});
static HEADING: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^(?:(?:please|bitte|as|als|eine?|a|folgende|die)\s+)*$").unwrap()
});
static END_VERB: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(?:erstellen|anlegen|hinzufügen|ergänzen|aufteilen|zerlegen)\b").unwrap()
});
static NEGATED: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)\b(?:not|no|never|don['’]t|without|avoid|kein(?:e|en|em|er|es)?|ohne|nicht|nie)\b",
    )
    .unwrap()
});
static JOIN: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)^\s*(?:and|und|&)\s+(?:(?:a|eine?|the|die)\s+)?$").unwrap());
static SEPARATOR: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)[.!?;,\n]|\b(?:but|aber|sondern)\b").unwrap());

pub(in super::super) fn step_permissions(notes: &[&str]) -> (bool, bool) {
    let mut allowed = [false; 2];
    let mut denied = [false; 2];
    for clause in notes.iter().flat_map(|note| SEPARATOR.split(note)) {
        let clause = clause.trim();
        let mut previous = None;
        for kind in KIND.captures_iter(clause) {
            let index = usize::from(kind.name("child").is_none());
            let noun = kind.get(0).unwrap();
            let before = &clause[..noun.start()];
            let after = clause[noun.end()..].trim_start();
            let joined = previous.is_some_and(|end| JOIN.is_match(&before[end..]));
            previous = None;
            let heading = HEADING.is_match(before);
            let postfix = heading && END_VERB.is_match(after);
            if NEGATED.is_match(before) || (postfix && NEGATED.is_match(after)) {
                denied[index] = true;
            } else if joined
                || CREATE.is_match(before)
                || postfix
                || (heading && (after.is_empty() || after.starts_with(':')))
            {
                allowed[index] = true;
                previous = Some(noun.end());
            }
        }
    }
    (allowed[0] && !denied[0], allowed[1] && !denied[1])
}

/// Include completed steps too, so another request cannot re-open them.
pub(in super::super) fn existing_steps(
    tx: &mut Transaction,
    id: Uuid,
) -> Result<(Vec<String>, Vec<String>)> {
    let row = tx.query_one(
        "SELECT ARRAY(SELECT c.title FROM pilot.issues c WHERE c.parent_id=p.id
                      AND c.context=p.context AND (p.external_origin OR NOT c.external_origin)
                      ORDER BY c.number),
                ARRAY(SELECT item->>'text' FROM jsonb_array_elements(p.checklist) WITH ORDINALITY AS a(item,pos)
                      ORDER BY pos)
         FROM pilot.issues p WHERE p.id=$1", &[&id])?;
    Ok((row.get(0), row.get(1)))
}

fn additions<'a>(
    allowed: bool,
    existing: &[String],
    proposed: &'a [String],
) -> Result<Vec<&'a str>> {
    ensure!(proposed.is_empty() || allowed, "Unrequested task steps");
    ensure!(proposed.len() <= 12, "Too many task steps");
    let key = |s: &str| {
        s.split_whitespace()
            .collect::<Vec<_>>()
            .join(" ")
            .to_lowercase()
    };
    let mut seen: HashSet<_> = existing.iter().map(|s| key(s)).collect();
    let mut fresh = vec![];
    for title in proposed {
        let text = title.trim();
        ensure!(
            !text.is_empty() && text.chars().count() <= 350 && !title.chars().any(char::is_control),
            "Invalid task step"
        );
        if seen.insert(key(text)) {
            fresh.push(text);
        }
    }
    Ok(fresh)
}

/// Called in the same transaction as the parent edit and note consumption.
/// Derive placement locally, including a project assigned by this update.
pub(in super::super) fn add_steps(
    tx: &mut Transaction,
    id: Uuid,
    (allow_children, allow_items): (bool, bool),
    subtasks: &[String],
    checklist: &[String],
) -> Result<()> {
    if subtasks.is_empty() && checklist.is_empty() {
        return Ok(());
    }
    let row = tx
        .query_opt(
            "SELECT context,project FROM pilot.issues WHERE id=$1 AND NOT completed FOR UPDATE",
            &[&id],
        )?
        .context("Task is no longer open")?;
    let (children, items) = existing_steps(tx, id)?;
    let children = additions(allow_children, &children, subtasks)?;
    let items = additions(allow_items, &items, checklist)?;
    for title in children {
        create(tx, title, row.get(0), Some(id), row.get(1))?;
    }
    if !items.is_empty() {
        let extra: Vec<_> = items
            .into_iter()
            .map(|text| Item {
                text: text.into(),
                done: false,
            })
            .collect();
        tx.execute(
            "UPDATE pilot.issues SET checklist=checklist || $2::jsonb WHERE id=$1",
            &[&id, &json!(extra)],
        )?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_explicit_requests_authorize_each_kind() {
        for text in [
            "Subtasks: book venue, order lunch",
            "Create subtasks for the visit",
            "Use subtasks",
            "Do not add a checklist but use subtasks",
            "Please split this into two sub-tasks",
            "Bitte Teilaufgaben für die Buchung anlegen",
            "Lege zwei Unteraufgaben an",
            "Erstelle eine Teilaufgabe",
        ] {
            assert_eq!(step_permissions(&[text]), (true, false), "{text}");
        }
        for text in [
            "Checklist: compare prices, order tickets",
            "Add checklist items for each appointment",
            "Add item verify delivery to the checklist",
            "Create checklist items from the list",
            "Checkliste erstellen",
            "Erstelle eine Checkliste für die Reise",
            "Bitte folgende Checklistenpunkte hinzufügen",
            "Make a checklist",
        ] {
            assert_eq!(step_permissions(&[text]), (false, true), "{text}");
        }
        assert_eq!(
            step_permissions(&["Create subtasks and a checklist"]),
            (true, true)
        );
        assert_eq!(
            step_permissions(&["Keine Unteraufgaben, füge eine Checkliste hinzu"]),
            (false, true)
        );
        assert_eq!(
            step_permissions(&["Create tasks", "Add subtasks", "Do not add subtasks"]),
            (false, false)
        );
        for text in [
            "Read the checklist and the subtasks",
            "Create a report about subtasks",
            "Bitte keine Teilaufgaben anlegen",
            "Do not add subtasks or checklist items",
            "Don't make a checklist",
            "Checkliste bitte nicht anlegen",
            "Ohne Checkliste",
        ] {
            assert_eq!(step_permissions(&[text]), (false, false), "{text}");
        }
    }

    #[test]
    fn steps_are_bounded_and_append_only() {
        let labels = ["Review price".to_owned()];
        assert!(additions(false, &[], &labels).is_err());
        assert!(additions(false, &[], &[]).unwrap().is_empty());
        for text in [" ", "two\nlines", "\titem", &"ä".repeat(351)] {
            assert!(additions(true, &[], &[text.to_owned()]).is_err());
        }
        assert!(additions(true, &[], &vec!["item".into(); 13]).is_err());
        let proposed = ["REVIEW  price", " Book train ", "book train", "Pack"].map(String::from);
        assert_eq!(
            additions(true, &labels, &proposed).unwrap(),
            ["Book train", "Pack"]
        );
    }
}
