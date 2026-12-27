//! Evidence is computed on demand. Only an explicit reader command may save it.
use super::super::super::{ContactEdit, ContactStyle};
use super::super::reader::{Source, original};
use super::*;

struct Pair<'a> {
    context: &'a str,
    sender: &'a str,
    recipient: &'a str,
}

impl Pair<'_> {
    fn saved(&self, client: &mut impl GenericClient) -> Result<Option<(Uuid, Value)>> {
        Ok(client
            .query_opt(
                "SELECT version,style FROM pilot.contact_preferences
             WHERE context=$1 AND sender=$2 AND recipient=$3",
                &[&self.context, &self.sender, &self.recipient],
            )?
            .map(|row| (row.get(0), row.get(1))))
    }

    // Only the private adapter receives these references and bodies. Recheck
    // membership after reading MIME without holding database locks over I/O.
    fn history(
        &self,
        client: &mut Client,
        exclude: Option<&str>,
    ) -> Result<(Vec<Value>, Vec<Value>)> {
        let incoming = client
            .query(
                "SELECT jsonb_build_object('key',s.local_key,'fingerprint',s.fingerprint,
                'revision',m.revision,'date',to_char(to_timestamp(m.sent_at),'YYYY-MM-DD'))
             FROM pilot.sources s JOIN pilot.messages m ON m.id=s.message_id
             WHERE s.uid IS NOT NULL AND $1=ANY(m.contexts) AND s.sender=$2 AND m.id IS DISTINCT FROM $3
               AND NOT s.suppressed AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
             ORDER BY m.sent_at DESC,m.id LIMIT 16",
                &[&self.context, &self.recipient, &exclude],
            )?
            .into_iter()
            .map(|r| r.get(0))
            .collect();
        let sent = client.query(
            "SELECT jsonb_build_object('id',d.id,'body',d.body,'date',to_char(d.changed_at,'YYYY-MM-DD'))
             FROM pilot.draft_scope v JOIN pilot.drafts d ON v.id=d.id
             WHERE v.context=$1 AND d.sender=$2 AND d.recipient=$3 AND d.state='sent'
               AND cardinality(d.cc)=0
             ORDER BY d.changed_at DESC,d.id LIMIT 3",
            &[&self.context,&self.sender,&self.recipient])?.into_iter().map(|r|r.get(0)).collect();
        Ok((incoming, sent))
    }

    fn lookup(
        &self,
        client: &mut Client,
        live: &Live,
        id: Option<&str>,
        source: Option<&Source>,
        draft: Option<&str>,
    ) -> Result<Value> {
        if let Some((version, style)) = self.saved(client)? {
            return Ok(
                json!({"version":version,"confirmed_style":style,"examples":[],"conflicts":[]}),
            );
        }
        let history = self.history(client, id)?;
        let (incoming, sent) = &history;
        let mut result = live.source(json!({"correspondence":{
            "recipient":self.recipient,"sender":self.sender,
            "source":source.map(|s|[&s.key,&s.fingerprint]),
            "incoming":incoming.iter().map(|r|[&r["key"],&r["fingerprint"]]).collect::<Vec<_>>(),
            "sent":sent.iter().map(|r|&r["body"]).collect::<Vec<_>>(),"draft":draft
        }}))?;
        ensure!(
            self.history(client, id)? == history && self.saved(client)?.is_none(),
            "Correspondence changed. Refresh before retrying."
        );
        for entry in result["examples"]
            .as_array_mut()
            .context("Missing examples")?
        {
            let rows = if entry["source"] == "sent" {
                sent
            } else {
                incoming
            };
            let index = entry["index"].as_u64().context("Missing example index")? as usize;
            entry["date"] = rows.get(index).context("Invalid example index")?["date"].clone();
        }
        result["confirmed_style"] = Value::Null;
        Ok(result)
    }
}

pub(in super::super::super) enum Identity<'a> {
    Automatic,
    Draft(Option<&'a str>),
}

fn lookup(
    client: &mut Client,
    live: &Live,
    context: &str,
    identity: Identity<'_>,
    envelope: Value,
    source: Option<(&str, &Source)>,
) -> Result<Value> {
    let recipient = envelope["to"].as_str().context("Missing recipient")?;
    ensure!(address(recipient), "Provide one email address");
    let hints: Vec<String> = serde_json::from_value(envelope["identities"].clone())?;
    // An edit keeps the draft's sender, even when it is still unset and
    // someone has since configured a default for this context.
    let sender = match identity {
        Identity::Automatic => sender_for(client, context, &hints)?,
        Identity::Draft(from) => from.map(str::to_owned),
    };
    let mut result = if let Some(sender) = sender.as_deref() {
        Pair {
            context,
            sender,
            recipient,
        }
        .lookup(client, live, source.map(|s| s.0), source.map(|s| s.1), None)?
    } else {
        json!({"confirmed_style":null,"examples":[],"conflicts":[]})
    };
    result.as_object_mut().unwrap().remove("version");
    if let Some((version, text)) = notes::confirmed(client, context, recipient)? {
        result["recipient_notes_version"] = json!(version);
        result["recipient_notes"] = json!(text);
    }
    result["recipient"] = json!(recipient);
    result["sender"] = json!(sender);
    result["recipient_name"] = envelope["recipient_name"].clone();
    result["subject"] = envelope["subject"].clone();
    Ok(result)
}

pub(in super::super::super) fn for_reply(
    client: &mut Client,
    live: &Live,
    context: &str,
    id: &str,
    identity: Identity<'_>,
) -> Result<Value> {
    let source = original(client, context, id)?;
    let envelope = live.source(json!({"reply_envelope":[source.key,source.fingerprint]}))?;
    let result = lookup(
        client,
        live,
        context,
        identity,
        envelope,
        Some((id, &source)),
    )?;
    ensure!(
        original(client, context, id)? == source,
        "Message changed. Refresh mail."
    );
    Ok(result)
}

pub(in super::super::super) fn for_recipient(
    client: &mut Client,
    live: &Live,
    context: &str,
    to: &str,
    identity: Identity<'_>,
) -> Result<Value> {
    let (local, domain) = to.split_once('@').context("Provide one email address")?;
    let envelope = json!({"to":format!("{local}@{}",domain.to_ascii_lowercase()),"identities":[],"recipient_name":""});
    lookup(client, live, context, identity, envelope, None)
}

fn draft(
    client: &mut impl GenericClient,
    context: &str,
    id: Uuid,
    revision: i64,
) -> Result<postgres::Row> {
    client
        .query_opt(
            "SELECT d.sender,d.recipient,d.source,d.body FROM pilot.drafts d
         JOIN pilot.draft_scope v ON v.id=d.id
         WHERE v.context=$1 AND d.id=$2 AND d.revision=$3 AND d.state IN ('ready','sent')
           AND d.sender IS NOT NULL AND d.recipient IS NOT NULL",
            &[&context, &id, &revision],
        )?
        .context("Draft unavailable or changed. Refresh the Outbox and check From.")
}

pub(in super::super::super) fn review(
    client: &mut Client,
    live: &Live,
    context: &str,
    id: Uuid,
    revision: i64,
) -> Result<Value> {
    let row = draft(client, context, id, revision)?;
    let pair = Pair {
        context,
        sender: row.get(0),
        recipient: row.get(1),
    };
    let source_id: Option<&str> = row.get(2);
    let source = source_id
        .map(|s| original(client, context, s))
        .transpose()?;
    let data = pair.lookup(client, live, source_id, source.as_ref(), row.get(3))?;
    draft(client, context, id, revision)?;
    let confirmed = !data["confirmed_style"].is_null();
    let style = if confirmed {
        &data["confirmed_style"]
    } else {
        &data["suggestion"]
    };
    let mut evidence = Vec::new();
    for example in data["examples"].as_array().context("Missing examples")? {
        let label = match example["source"].as_str() {
            Some("sent") => "Sent",
            Some("quoted") => "Quoted reply",
            Some("received") => "Received",
            _ => continue,
        };
        evidence.push(format!(
            "{} {}",
            label,
            example["date"].as_str().unwrap_or_default()
        ));
    }
    for field in data["conflicts"].as_array().context("Missing conflicts")? {
        evidence.push(format!(
            "Conflicting {}",
            field.as_str().unwrap_or_default()
        ));
    }
    Ok(json!({"version":data["version"],"style":style,"confirmed":confirmed,"evidence":evidence}))
}

fn validate(style: &ContactStyle) -> Result<()> {
    let fields = [
        &style.salutation,
        &style.formality,
        &style.closing,
        &style.signature,
    ];
    ensure!(
        fields.iter().any(|s| !s.is_empty())
            && fields.iter().all(|s| s.trim() == s.as_str()
                && s.chars().count() <= 120
                && s.chars().all(printable))
            && matches!(style.formality.as_str(), "" | "du" | "Sie"),
        "Invalid correspondence preference"
    );
    Ok(())
}

pub(in super::super::super) fn confirm(client: &mut Client, edit: &ContactEdit) -> Result<Value> {
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    if let Some(receipt) =
        db::begin_command(&mut tx, edit.request_id, &digest(&("contact", edit))?)?
    {
        return Ok(receipt);
    }
    let row = draft(&mut tx, &edit.context, edit.id, edit.revision)?;
    let pair = Pair {
        context: &edit.context,
        sender: row.get(0),
        recipient: row.get(1),
    };
    ensure!(
        pair.saved(&mut tx)?.map(|s| s.0) == edit.version,
        "Preferences changed. Review them again."
    );
    if let Some(style) = &edit.style {
        validate(style)?;
        tx.execute(
            "INSERT INTO pilot.contact_preferences(context,sender,recipient,style,version)
             VALUES ($1,$2,$3,$4,$5) ON CONFLICT(context,sender,recipient)
             DO UPDATE SET style=excluded.style,version=excluded.version,confirmed_at=now()",
            &[
                &pair.context,
                &pair.sender,
                &pair.recipient,
                &json!(style),
                &Uuid::new_v4(),
            ],
        )?;
    } else {
        ensure!(edit.version.is_some(), "No saved preferences");
        tx.execute(
            "DELETE FROM pilot.contact_preferences WHERE context=$1 AND sender=$2 AND recipient=$3",
            &[&pair.context, &pair.sender, &pair.recipient],
        )?;
    }
    let result = json!({"confirmed":edit.style.is_some()});
    db::finish_command(&mut tx, edit.request_id, &result)?;
    tx.commit()?;
    Ok(result)
}
