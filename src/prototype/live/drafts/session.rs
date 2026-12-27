//! Context-scoped draft tools. A request to send is a marker for the reader.
//! No operation on this interface can enqueue a submission or approve a revision.
use super::super::reader::SESSION_SOURCE;
use super::*;

#[derive(Deserialize)]
#[serde(deny_unknown_fields, rename_all = "snake_case")]
#[allow(
    clippy::enum_variant_names,
    reason = "Variant names serialize to the public tool protocol"
)]
enum Action {
    DraftList {},
    DraftRead {
        id: Uuid,
    },
    DraftCreate {
        body: String,
        expected_sender: Option<String>,
        to: Option<String>,
        #[serde(default)]
        cc: Vec<String>,
        subject: Option<String>,
        message_id: Option<String>,
        task: Option<String>,
    },
    DraftEdit {
        id: Uuid,
        revision: i64,
        body: Option<String>,
        cc: Option<Vec<String>>,
        task: Option<String>,
    },
    DraftDiscard {
        id: Uuid,
        revision: i64,
    },
    DraftRequestSend {
        id: Uuid,
        revision: i64,
    },
}

const METADATA: &str = "SELECT jsonb_build_object(
        'id',d.id,'revision',d.revision,'state',d.state,'source',d.source,'task',v.task_key,
        'to',d.recipient,'cc',d.cc,'subject',v.subject,'from',d.sender,'confirmation_requested',v.requested)";

fn list(client: &mut Client, context: &str) -> Result<Value> {
    let drafts = client.query(&format!("{METADATA}
        FROM pilot.draft_scope v JOIN pilot.drafts d ON v.id=d.id
        WHERE v.context=$1 ORDER BY v.requested DESC,(d.state='sent'),d.changed_at DESC,d.id LIMIT 25"),
        &[&context])?.into_iter().map(|r| r.get::<_,Value>(0)).collect::<Vec<_>>();
    Ok(json!({"drafts":drafts}))
}

fn read(client: &mut Client, context: &str, id: Uuid) -> Result<Value> {
    let row = client
        .query_opt(
            &format!(
                "{METADATA}
        || jsonb_build_object('body',d.body,'problem',d.problem)
        FROM pilot.draft_scope v JOIN pilot.drafts d ON v.id=d.id
        WHERE v.context=$1 AND d.id=$2"
            ),
            &[&context, &id],
        )?
        .context("Draft unavailable")?;
    Ok(row.get(0))
}

struct Prepared {
    source: Option<String>,
    task: Option<String>,
    source_revision: Option<i64>,
    expected_sender: Option<String>,
    mail: Generated,
    cc: Vec<String>,
}

fn check_body(body: &str) -> Result<()> {
    ensure!(
        body_valid(body),
        "Use a nonblank body of at most 32768 UTF-8 bytes with printable text, line breaks and tabs."
    );
    Ok(())
}

impl Prepared {
    fn insert(self, tx: &mut Transaction, context: &str) -> Result<Uuid> {
        if let Some(id) = &self.source {
            let source = tx
                .query_opt(SESSION_SOURCE, &[id, &context])?
                .context("Message unavailable")?;
            ensure!(
                Some(source.get::<_, i64>(2)) == self.source_revision,
                "Message changed"
            );
            ensure!(
                tx.query_opt(
                    "SELECT 1 FROM pilot.drafts
                WHERE source=$1 AND state NOT IN ('discarded','sent')",
                    &[id]
                )?
                .is_none(),
                "Message already has an active reply"
            );
        }
        let task_id = self
            .task
            .as_deref()
            .map(|key| draft_task(tx, context, key))
            .transpose()?;
        let draft = Uuid::new_v4();
        let m = self.mail;
        let sender = sender_for(tx, context, &m.identities)?;
        // The MCP bridge echoes the lookup result, including an empty sender.
        // This is a precondition only, never an address to be written.
        if let Some(expected) = self.expected_sender {
            ensure!(
                sender.as_deref().unwrap_or_default() == expected,
                "Sending account changed. Call reply_context again before creating the draft"
            );
        }
        tx.execute(
            "INSERT INTO pilot.drafts
            (id,source,session_context,state,sender,recipient,subject,body,parent,refs,identities,cc,task_id)
            VALUES ($1,$2,$3,'ready',$4,$5,$6,$7,$8,$9,$10,$11,$12)",
            &[
                &draft,
                &self.source,
                &context,
                &sender,
                &m.to,
                &m.subject,
                &m.body,
                &m.parent,
                &m.references,
                &m.identities,
                &self.cc,
                &task_id,
            ],
        )?;
        Ok(draft)
    }
}

// Read only envelope fields from the authenticated source adapter, outside the
// write lock. Recheck source membership and revision under the lock at insert.
fn prepare(client: &mut Client, live: &Live, context: &str, action: Action) -> Result<Prepared> {
    let Action::DraftCreate {
        body,
        expected_sender,
        to,
        cc,
        subject,
        message_id,
        task,
    } = action
    else {
        anyhow::bail!("Expected a draft")
    };
    check_body(&body)?;
    let (mail, source_revision) = if let Some(id) = &message_id {
        ensure!(
            task.is_none(),
            "A reply inherits its task from the source message"
        );
        ensure!(
            to.is_none() && subject.is_none(),
            "A reply inherits its destination and subject"
        );
        let row = client
            .query_opt(SESSION_SOURCE, &[id, &context])?
            .context("Message unavailable")?;
        let key: &str = row.get(0);
        let fingerprint: &str = row.get(1);
        let mut envelope = live.source(json!({"reply_envelope":[key,fingerprint]}))?;
        let fields = envelope.as_object_mut().context("Invalid reply envelope")?;
        fields.remove("recipient_name");
        fields.insert("body".into(), Value::String(body));
        (
            serde_json::from_value::<Generated>(envelope)?,
            Some(row.get(2)),
        )
    } else {
        let to = to.context("Provide a destination")?;
        let (local, domain) = to.split_once('@').context("Provide one email address")?;
        let to = format!("{local}@{}", domain.to_ascii_lowercase());
        ensure!(
            address(&to),
            "Use one bare To address of at most 254 bytes."
        );
        let subject = subject.context("Provide a subject")?;
        ensure!(
            !subject.trim().is_empty()
                && subject.chars().count() <= 2000
                && subject.chars().all(printable),
            "Use a nonblank subject of at most 2000 printable characters."
        );
        (
            Generated {
                to,
                subject,
                body,
                parent: None,
                references: vec![],
                identities: vec![],
            },
            None,
        )
    };
    ensure!(
        mail.valid(),
        "Invalid reply headers. Check the original message."
    );
    Ok(Prepared {
        source: message_id,
        task,
        source_revision,
        expected_sender,
        cc: normalize_cc(&mail.to, cc)?,
        mail,
    })
}

pub(in super::super::super) fn session(
    client: &mut Client,
    live: &Live,
    context: &str,
    action: &str,
    args: Value,
    request_id: Uuid,
    guard: Option<super::super::super::sessions::Guard>,
) -> Result<Value> {
    ensure!(
        args.is_object() && db::context(client, context)?,
        "Invalid draft request"
    );
    ensure!(
        args.get("from").is_none(),
        "Only the user can choose From in the Outbox (Ctrl-w O then f). Omit from when writing a draft."
    );
    let hash = digest(&("session", context, action, &args))?;
    let input: Action = serde_json::from_value(json!({(action):args}))?;
    let mut copies = None;
    let mut task_key = None;
    let (prepared, id, revision, state, body) = match input {
        Action::DraftList {} => return list(client, context),
        Action::DraftRead { id } => return read(client, context, id),
        create @ Action::DraftCreate { .. } => (
            Some(prepare(client, live, context, create)?),
            None,
            None,
            "ready",
            None,
        ),
        Action::DraftEdit {
            id,
            revision,
            body,
            cc,
            task,
        } => {
            ensure!(
                body.is_some() || cc.is_some() || task.is_some(),
                "Provide body, CC or task"
            );
            copies = cc;
            task_key = task;
            if let Some(text) = &body {
                check_body(text)?;
            }
            (None, Some(id), Some(revision), "ready", body)
        }
        Action::DraftDiscard { id, revision } => {
            (None, Some(id), Some(revision), "discarded", None)
        }
        Action::DraftRequestSend { id, revision } => {
            (None, Some(id), Some(revision), "review", None)
        }
    };
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    if let Some(receipt) = db::begin_command(&mut tx, request_id, &hash)? {
        return Ok(receipt);
    }
    if let Some(gate) = guard {
        gate.check(&mut tx)?;
        if let Some(draft) = &prepared {
            gate.consume(&mut tx, &draft.mail.to, draft.source.as_deref(), None)?;
        } else if body.is_some() {
            let row=tx.query_opt("SELECT recipient,source FROM pilot.drafts WHERE id=$1 AND revision=$2 FOR UPDATE", &[&id,&revision])?.context("Draft changed")?;
            gate.consume(&mut tx, row.get(0), row.get(1), id)?;
        }
    }
    let id = if let Some(draft) = prepared {
        draft.insert(&mut tx, context)?
    } else {
        let id = id.context("Missing draft")?;
        let task_id = task_key
            .as_deref()
            .filter(|key| !key.is_empty())
            .map(|key| draft_task(&mut tx, context, key))
            .transpose()?;
        let cc = if let Some(copies) = copies {
            let draft = tx.query_opt(
                "SELECT d.recipient FROM pilot.drafts d JOIN pilot.draft_scope v ON v.id=d.id
                 WHERE v.context=$1 AND d.id=$2 AND d.revision=$3 AND d.state='ready' FOR UPDATE OF d",
                &[&context, &id, &revision],
            )?.context("Draft unavailable or changed")?;
            Some(normalize_cc(draft.get(0), copies)?)
        } else {
            None
        };
        let affected = tx.execute(
            "UPDATE pilot.drafts d SET
                changed_at=now(), revision=d.revision+($4<>'review')::int,
                state=CASE WHEN $4='discarded' THEN 'discarded' ELSE 'ready' END,
                review_revision=CASE WHEN $4='review' THEN d.revision END,
                body=CASE WHEN $4='discarded' THEN NULL ELSE coalesce($5,d.body) END,
                cc=coalesce($6,d.cc),lease_until=NULL,
                task_id=CASE WHEN $7 THEN $8 ELSE d.task_id END,
                problem=CASE WHEN $4='review' THEN d.problem END
            FROM pilot.draft_scope v
            WHERE v.id=d.id AND v.context=$1 AND d.id=$2 AND d.revision=$3
                AND (NOT $7 OR d.source IS NULL)
                AND (d.state='ready' OR ($4='discarded' AND d.state IN ('pending','failed')))",
            &[
                &context,
                &id,
                &revision,
                &state,
                &body,
                &cc,
                &task_key.is_some(),
                &task_id,
            ],
        )?;
        ensure!(
            affected == 1,
            "Draft unavailable or changed. Check the outbox"
        );
        id
    };
    // Persist only the outcome, never another copy of the message or envelope.
    let result: Value = tx
        .query_one(
            "SELECT jsonb_build_object('id',id,'revision',revision,'state',state,
        'confirmation_requested',state='ready' AND review_revision IS NOT DISTINCT FROM revision)
        FROM pilot.drafts WHERE id=$1",
            &[&id],
        )?
        .get(0);
    db::finish_command(&mut tx, request_id, &result)?;
    tx.commit()?;
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn body_errors_explain_byte_limit_without_quoting_text() {
        let body = "ä".repeat(16_384);
        check_body(&body).unwrap();
        let error = check_body(&(body + "private")).unwrap_err().to_string();
        assert!(error.contains("32768 UTF-8 bytes") && !error.contains("private"));
        assert!(check_body(" \n\t").is_err());
    }
}
