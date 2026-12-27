//! The session can only propose. The reader can save, clear and dismiss.
//! Neither proposals nor previous versions are part of the drafting input.
use super::super::super::RecipientNotesEdit;
use super::*;
use serde::Serialize;

pub(in super::super::super) fn confirmed(
    client: &mut Client,
    context: &str,
    recipient: &str,
) -> Result<Option<(Uuid, String)>> {
    Ok(client
        .query_opt(
            "SELECT version,body FROM pilot.recipient_notes
         WHERE context=$1 AND recipient=$2 AND version IS NOT NULL",
            &[&context, &recipient],
        )?
        .map(|r| (r.get(0), r.get(1))))
}

pub(in super::super::super) fn directory(client: &mut Client, context: &str) -> Result<Value> {
    ensure!(db::context(client, context)?, "Unknown context");
    let rows = client.query(
        "SELECT recipient,proposal_version IS NOT NULL AS pending
         FROM pilot.recipient_notes WHERE context=$1 ORDER BY pending DESC,recipient",
        &[&context],
    )?;
    Ok(Value::Array(
        rows.into_iter()
            .map(|r| json!({"recipient":r.get::<_,String>(0),"pending":r.get::<_,bool>(1)}))
            .collect(),
    ))
}

#[derive(Default, Serialize)]
struct Document {
    version: Option<Uuid>,
    text: String,
    proposal_version: Option<Uuid>,
    proposal: Option<String>,
}

fn read(client: &mut impl GenericClient, context: &str, recipient: &str) -> Result<Document> {
    ensure!(db::context(client, context)?, "Unknown context");
    Ok(client
        .query_opt(
            "SELECT version,coalesce(body,''),proposal_version,proposal FROM pilot.recipient_notes
         WHERE context=$1 AND recipient=$2",
            &[&context, &recipient],
        )?
        .map(|r| Document {
            version: r.get(0),
            text: r.get(1),
            proposal_version: r.get(2),
            proposal: r.get(3),
        })
        .unwrap_or_default())
}

pub(in super::super::super) fn notes(
    client: &mut Client,
    context: &str,
    recipient: &str,
) -> Result<Value> {
    let recipient = bare_address(recipient).context("Provide one email address")?;
    let mut result = serde_json::to_value(read(client, context, &recipient)?)?;
    result["context"] = json!(context);
    result["recipient"] = json!(recipient);
    Ok(result)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(in super::super::super) struct Proposal {
    to: String,
    text: String,
    version: Option<Uuid>,
}

#[derive(Serialize)]
enum Change<'a> {
    Propose {
        version: Option<Uuid>,
        text: &'a str,
    },
    Save(&'a RecipientNotesEdit),
    Reject(Uuid),
}

fn validate(text: &str) -> Result<()> {
    ensure!(
        text.len() <= 8000
            && text
                .chars()
                .all(|c| matches!(c, '\n' | '\t') || printable(c)),
        "Use plain Markdown up to 8000 bytes"
    );
    Ok(())
}

pub(in super::super::super) fn propose_notes(
    client: &mut Client,
    context: &str,
    request_id: Uuid,
    proposal: Proposal,
    guard: Option<super::super::super::sessions::Guard>,
) -> Result<Value> {
    change(
        client,
        context,
        &proposal.to,
        request_id,
        Change::Propose {
            version: proposal.version,
            text: &proposal.text,
        },
        guard,
    )
}

pub(in super::super::super) fn save_notes(
    client: &mut Client,
    edit: &RecipientNotesEdit,
) -> Result<Value> {
    change(
        client,
        &edit.context,
        &edit.recipient,
        edit.request_id,
        Change::Save(edit),
        None,
    )
}

pub(in super::super::super) fn reject_notes(
    client: &mut Client,
    context: &str,
    recipient: &str,
    request_id: Uuid,
    proposal_version: Uuid,
) -> Result<Value> {
    change(
        client,
        context,
        recipient,
        request_id,
        Change::Reject(proposal_version),
        None,
    )
}

fn change(
    client: &mut Client,
    context: &str,
    recipient: &str,
    request_id: Uuid,
    change: Change<'_>,
    guard: Option<super::super::super::sessions::Guard>,
) -> Result<Value> {
    let recipient = bare_address(recipient).context("Provide one email address")?;
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    let hash = digest(&("recipient_notes", context, &recipient, &change))?;
    if let Some(result) = db::begin_command(&mut tx, request_id, &hash)? {
        return Ok(result);
    }
    if let Some(gate) = guard {
        gate.check(&mut tx)?;
        gate.consume_note(&mut tx, &recipient)?;
    }
    let current = read(&mut tx, context, &recipient)?;
    let result = match change {
        Change::Propose { version, text } => {
            validate(text)?;
            ensure!(
                !text.trim().is_empty() && text.trim() != current.text.trim(),
                "Propose a change to the recipient notes"
            );
            ensure!(
                version == current.version,
                "Recipient notes changed. Check reply_context again."
            );
            ensure!(
                current.proposal_version.is_none(),
                "A proposal is awaiting review in Outbox (R)."
            );
            tx.execute(
                "INSERT INTO pilot.recipient_notes(context,recipient,proposal,proposal_version)
                 VALUES ($1,$2,$3,$4) ON CONFLICT(context,recipient)
                 DO UPDATE SET proposal=excluded.proposal,proposal_version=excluded.proposal_version",
                 &[&context,&recipient,&text,&Uuid::new_v4()])?;
            json!({"recipient":recipient,"status":"pending_review","review":"Open Outbox and press R. Only confirmed notes guide drafts."})
        }
        Change::Save(edit) => {
            validate(&edit.text)?;
            ensure!(
                current.version == edit.version
                    && current.proposal_version == edit.proposal_version,
                "Recipient notes changed. Reopen them before saving."
            );
            let clear = edit.text.trim().is_empty();
            if clear {
                ensure!(edit.version.is_some(), "No recipient notes to clear");
                tx.execute(
                    "DELETE FROM pilot.recipient_notes WHERE context=$1 AND recipient=$2",
                    &[&context, &recipient],
                )?;
            } else {
                tx.execute(
                    "INSERT INTO pilot.recipient_notes(context,recipient,body,version,confirmed_at)
                     VALUES ($1,$2,$3,$4,now()) ON CONFLICT(context,recipient) DO UPDATE SET
                     body=excluded.body,version=excluded.version,confirmed_at=now(),
                     proposal=NULL,proposal_version=NULL",
                    &[&context, &recipient, &edit.text, &Uuid::new_v4()],
                )?;
            }
            json!({"saved":!clear})
        }
        Change::Reject(version) => {
            ensure!(
                current.proposal_version == Some(version),
                "Proposal changed. Reopen recipient notes."
            );
            let sql = if current.version.is_none() {
                "DELETE FROM pilot.recipient_notes WHERE context=$1 AND recipient=$2"
            } else {
                "UPDATE pilot.recipient_notes SET proposal=NULL,proposal_version=NULL
                 WHERE context=$1 AND recipient=$2"
            };
            tx.execute(sql, &[&context, &recipient])?;
            json!({"rejected":true})
        }
    };
    db::finish_command(&mut tx, request_id, &result)?;
    tx.commit()?;
    Ok(result)
}
