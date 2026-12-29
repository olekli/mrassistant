//! A single comparison on a new needs-action. Candidates are evidence,
//! never a general capability to edit other tasks in the context.
use super::{Context, Result, TaskResult, Transaction, Uuid, Value, ensure, intake, json, tasks};
use regex::Regex;
use std::sync::LazyLock;

pub(super) fn check_priority(priority: Option<i16>, notes: &[&str]) -> Result<()> {
    static REQUEST: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"(?i)\b(?:p|priority|priorität)\s*[:=]?\s*([1-4])\b").unwrap()
    });
    if let Some(value) = priority {
        let expected = value.to_string();
        let mut requests = notes.iter().flat_map(|note| REQUEST.captures_iter(note));
        ensure!(
            requests.next().is_some_and(|m| m[1] == expected) && requests.all(|m| m[1] == expected),
            "Priority must be explicit in a note"
        );
    }
    Ok(())
}

/// Bound the model input even in a large context. Rank shared words and
/// reference numbers ahead of recency. Never include private message notes,
/// previous mail summaries, other pending matches or stricter evidence.
pub(super) fn candidates(tx: &mut Transaction, id: Uuid, strict: bool) -> Result<Value> {
    let rows = tx.query(
        "WITH source AS (
            SELECT i.context,i.external_origin,tsvector_to_array(to_tsvector('simple',
                concat_ws(' ',i.title,m.message_note))) AS words
            FROM pilot.issues i JOIN pilot.messages m ON m.id=i.route_message WHERE i.id=$1
        ), choices AS (
            SELECT t.number,t.title,t.revision,source.words,
                CASE WHEN NOT coalesce(t.summary_from_mail, EXISTS(
                    SELECT FROM pilot.messages m WHERE m.issue_id=t.id AND m.headers->>'summary'=t.summary
                )) THEN left(t.summary,500) END AS description
            FROM source JOIN pilot.issues t ON t.context=source.context
            WHERE t.id<>$1 AND NOT t.completed AND t.route_message IS NULL
              AND t.clarification IS NULL AND NOT t.note_pending
              AND NOT EXISTS(SELECT FROM pilot.instructions WHERE issue_id=t.id AND consumed_at IS NULL)
              AND (NOT t.external_origin OR (source.external_origin AND t.summary_from_mail IS FALSE))
              AND NOT EXISTS(SELECT FROM pilot.messages m WHERE m.issue_id=t.id
                  AND (NOT $2 AND pilot.strict_contexts(m.contexts)
                       OR NOT source.external_origin AND (m.id LIKE 'imap:%' OR m.id LIKE 'slack:%')))
        )
        SELECT jsonb_build_object('key','PILOT-'||number,'title',left(title,350),
            'summary',description,'revision',revision)
        FROM choices
        ORDER BY (SELECT coalesce(sum(CASE WHEN word ~ '[0-9]' THEN 5 ELSE 1 END),0)
                  FROM unnest(tsvector_to_array(to_tsvector('simple',concat_ws(' ',title,description)))) AS word
                  WHERE length(word)>=3 AND word=ANY(words)) DESC, number DESC LIMIT 24",
        &[&id,&strict])?;
    Ok(Value::Array(
        rows.into_iter().map(|row| row.get(0)).collect(),
    ))
}

pub(super) enum Outcome {
    Separate,
    Review(Value),
    Combined(Uuid, String),
}

fn description(raw: &str) -> Result<String> {
    ensure!(
        raw.chars().count() <= 500 && !raw.chars().any(char::is_control),
        "Invalid association description"
    );
    intake::clean_summary(raw)
}

pub(super) fn decide(
    tx: &mut Transaction,
    id: Uuid,
    input: &Value,
    result: &TaskResult,
) -> Result<Outcome> {
    let relation = result.relation.as_deref();
    let target = result.target.as_deref();
    let reason = result.clarification.as_deref();
    let combined = result.combined_summary.as_deref();
    let Some(candidates) = input["candidates"].as_array() else {
        ensure!(
            relation.is_none() && target.is_none() && reason.is_none() && combined.is_none(),
            "This update cannot associate tasks"
        );
        return Ok(Outcome::Separate);
    };
    let kind = match (relation, target, reason, combined) {
        (Some("independent"), None, None, None) => return Ok(Outcome::Separate),
        (Some("same"), Some(_), None, Some(_)) => "same",
        (Some("subtask"), Some(_), Some(_), None) => "subtask",
        (Some("ambiguous"), Some(_), Some(_), None) => "link",
        (Some("ambiguous"), None, Some(_), None) => "review",
        _ => anyhow::bail!("Invalid task relationship"),
    };
    let mut reason = reason.map(description).transpose()?;
    let source = tx.query_one(
        "SELECT i.route_message,m.revision,i.external_origin
        FROM pilot.issues i JOIN pilot.messages m ON m.id=i.route_message AND m.issue_id=i.id
        WHERE i.id=$1",
        &[&id],
    )?;
    let mut review = json!({"action":"review","message":source.get::<_,&str>(0),
        "message_revision":source.get::<_,i64>(1)});
    if let Some(key) = target {
        let candidate = candidates
            .iter()
            .find(|c| c["key"] == key)
            .context("Unlisted task")?;
        let number = tasks::number(key)?;
        let revision = candidate["revision"]
            .as_i64()
            .context("Missing candidate revision")?;
        let row = tx
            .query_opt(
                "SELECT id,external_origin FROM pilot.issues WHERE number=$1 AND revision=$2
            AND context=$3 AND NOT completed AND id<>$4 FOR UPDATE",
                &[&number, &revision, &input["context"].as_str(), &id],
            )?
            .context("Task changed")?;
        let destination: Uuid = row.get(0);
        // Keep the new task if the user already started working on it.
        // Combining external-only correspondence with a session-visible
        // task would change which tools can see that task.
        let untouched = input["revision"] == 1 && source.get::<_, bool>(2) == row.get::<_, bool>(1);
        let link = untouched && tasks::routing::mergeable(tx, id)?;
        if let Some(text) = combined {
            let text = description(text)?;
            if link {
                tasks::routing::combine(tx, id, destination)?;
                return Ok(Outcome::Combined(destination, text));
            }
            reason = Some(format!(
                "This may continue {key}. The task has separate work or access settings. Review the correspondence before linking it."
            ));
        }
        let no_steps = result.checklist.is_empty() && result.subtasks.is_empty();
        if (kind == "subtask" && untouched) || (kind == "link" && link && no_steps) {
            review["action"] = json!(kind);
            review["target"] = json!(key);
            review["number"] = json!(number);
            review["target_revision"] = json!(revision);
        }
    }
    review["reason"] = json!(reason.context("Missing clarification")?);
    Ok(Outcome::Review(review))
}
