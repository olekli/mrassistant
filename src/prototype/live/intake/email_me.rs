//! An opt-in exception to human triage. Only trusted mailbox capture can
//! establish eligibility. The classifier supplies descriptive text, never
//! the trigger, a command line, or a destination task.
use super::*;
use crate::prototype::Review;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Evidence {
    authserv_id: String,
    transcript: String,
}

#[derive(Deserialize, serde::Serialize)]
pub(super) struct Note {
    authserv_id: String,
    recipient: String,
    deadline: Option<String>,
}

impl Note {
    fn enabled(&self, tx: &mut Transaction) -> Result<bool> {
        Ok(tx
            .query_opt(
                "SELECT 1 FROM pilot.live WHERE $1::text=ANY(reply_senders)
                 AND context_settings->'email_me'->>$1::text=$2",
                &[&self.recipient, &self.authserv_id],
            )?
            .is_some())
    }
}

pub(super) fn capture(
    tx: &mut Transaction,
    mail: &Incoming,
    evidence: Evidence,
    headers: &mut Value,
) -> Result<()> {
    let Some(recipient) = mail::mailbox(&mail.to) else {
        return Ok(());
    };
    let text = evidence.transcript.trim();
    if mail::mailbox(&mail.from).as_deref() != Some("info@emailmeapp.net")
        || !mail.cc.is_empty()
        || !(mail.subject == "[emailme]" || mail.subject.starts_with("[emailme] "))
        || text.is_empty()
        || text == "[No text body]"
        || text.chars().count() > 9000
    {
        return Ok(());
    }
    let mut note = Note {
        authserv_id: evidence.authserv_id,
        recipient,
        deadline: None,
    };
    if note.enabled(tx)? {
        // Keep only the receiver evidence and deterministic deadline. A
        // transcription is never persisted as a trusted operator instruction.
        note.deadline = db::email_me_deadline(mail, text)?;
        headers["email_me"] = json!(note);
    }
    Ok(())
}

// The marker belongs only to the private capture, never the reader or model.
// Recheck the option on dispatch and again when committing the result.
pub(super) fn source(tx: &mut Transaction, mut headers: Value) -> Result<(Incoming, Option<Note>)> {
    let marker = headers
        .as_object_mut()
        .context("Missing headers")?
        .remove("email_me");
    let mut note = None;
    if let Some(marker) = marker {
        let captured: Note = serde_json::from_value(marker)?;
        if captured.enabled(tx)? {
            note = Some(captured);
        }
    }
    Ok((serde_json::from_value(headers)?, note))
}

pub(super) fn apply(
    tx: &mut Transaction,
    policies: &[Policy],
    mail: Incoming,
    context: &str,
    note: Note,
    title: &str,
) -> Result<()> {
    let message_id = &mail.id;
    ensure!(
        !title.trim().is_empty()
            && title.chars().count() <= 350
            && !title.chars().any(char::is_control),
        "Invalid Email Me title"
    );
    ensure!(
        tx.query_opt(
            "SELECT 1 FROM pilot.sources s JOIN pilot.model_calls c ON s.analysis_attempt=c.id
             WHERE s.message_id=$1 AND c.activity='mail_classify' AND c.gdpr_strict
               AND c.context IS NULL AND c.items=1 AND c.ok",
            &[message_id],
        )?
        .is_some(),
        "Missing successful strict classification"
    );
    // Route and review the new thread in one transaction. A reminder
    // about an order or invoice is not itself ledger evidence.
    super::route(tx, &mail, None, &[context.to_owned()], policies)?;
    tx.execute(
        "UPDATE pilot.messages SET finance_documents='[]' WHERE id=$1",
        &[message_id],
    )?;
    tx.execute(
        "UPDATE pilot.sources SET headers=headers-'email_me',summarized=true,
         extracted=true,attempts=0,failure=NULL,analysis_attempt=NULL,retry_at=now()
         WHERE message_id=$1",
        &[message_id],
    )?;
    let decision = Review {
        request_id: Uuid::new_v4(),
        message_id: message_id.clone(),
        revision: 1,
        line: "needs-action".into(),
        context: Some(context.to_owned()),
    };
    let receipt = db::apply_review(tx, &decision, None)?;
    // Never edit an existing task, even if a future route can inherit one.
    ensure!(receipt["created"] == true, "Expected a new task");
    ensure!(
        tx.execute(
            "UPDATE pilot.issues i SET title=$2,deadline=$3::text::date,route_message=NULL
             FROM pilot.messages m WHERE m.id=$1 AND i.id=m.issue_id",
            &[message_id, &title.trim(), &note.deadline],
        )? == 1,
        "Missing Email Me task"
    );
    super::review(tx, &decision, policies)
}
