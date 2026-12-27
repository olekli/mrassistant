//! The untrusted bridge can bypass stdio, but cannot select its caller, send
//! mail or manufacture a lookup. Conclusive writes are keyed by lease and input.
use super::*;

const CHECK: &str =
    "Call reply_context again for this exact recipient and message or draft before writing.";
#[derive(Clone, Copy)]
pub(in super::super) struct Guard {
    claim: Claim,
    proof: Option<Uuid>,
}
impl Guard {
    pub(super) fn approved(claim: Claim) -> Self {
        Self { claim, proof: None }
    }

    pub fn check(&self, tx: &mut postgres::Transaction) -> Result<()> {
        lifecycle::current(tx, self.claim)
    }

    fn take(&self, tx: &mut postgres::Transaction, recipient: &str) -> Result<postgres::Row> {
        let row=tx.query_opt("DELETE FROM pilot.session_lookups p USING pilot.sessions s
             WHERE p.session_id=$1 AND s.id=p.session_id AND p.proof=$2 AND p.expires>clock_timestamp()
             AND p.recipient=$3 AND p.notes_version IS NOT DISTINCT FROM
                (SELECT version FROM pilot.recipient_notes n WHERE n.context=s.context AND n.recipient=$3)
             AND (p.source IS NULL OR EXISTS(
                SELECT FROM pilot.messages m JOIN pilot.sources a ON m.id=a.message_id
                 WHERE m.id=p.source AND m.revision=p.mail_revision AND s.context=ANY(m.contexts)
                 AND a.uid IS NOT NULL AND NOT a.suppressed AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')))
             AND (p.draft IS NULL OR EXISTS(
                SELECT FROM pilot.drafts d JOIN pilot.draft_scope v ON v.id=d.id
                WHERE d.id=p.draft AND v.context=s.context AND d.revision=p.draft_revision
                  AND d.state='ready' AND d.recipient=p.recipient AND d.sender IS NOT DISTINCT FROM p.sender
                  AND d.source IS NOT DISTINCT FROM p.source))
             RETURNING p.source,p.draft",
             &[&self.claim.lease,&hash(self.proof.context(CHECK)?.as_bytes()),&recipient])?.context(CHECK)?;
        Ok(row)
    }

    pub fn consume_note(&self, tx: &mut postgres::Transaction, recipient: &str) -> Result<()> {
        self.take(tx, recipient)?;
        Ok(())
    }

    pub fn consume(
        &self,
        tx: &mut postgres::Transaction,
        recipient: &str,
        source: Option<&str>,
        draft: Option<Uuid>,
    ) -> Result<()> {
        let row = self.take(tx, recipient)?;
        ensure!(
            row.get::<_, Option<&str>>(0) == source && row.get::<_, Option<Uuid>>(1) == draft,
            CHECK
        );
        Ok(())
    }
}

fn lookup(
    client: &mut Client,
    live: &live::Live,
    scope: &Scope,
    request: Uuid,
    args: Value,
) -> Result<Value> {
    let id = scope.claim.lease;
    client.execute(
        "DELETE FROM pilot.session_lookups WHERE session_id=$1",
        &[&id],
    )?;
    let draft: Option<Uuid> = args
        .get("draft_id")
        .map(|v| serde_json::from_value(v.clone()))
        .transpose()?;
    let (source, version) = if let Some(draft) = draft {
        let row = client
            .query_opt(
                "SELECT source,revision FROM pilot.drafts d JOIN pilot.draft_scope v ON v.id=d.id
             WHERE d.id=$1 AND v.context=$2 AND d.state='ready'",
                &[&draft, &scope.context],
            )?
            .context(CHECK)?;
        (row.get::<_, Option<String>>(0), Some(row.get::<_, i64>(1)))
    } else {
        (args["message_id"].as_str().map(str::to_owned), None)
    };
    let revision: Option<i64> = if let Some(source) = &source {
        Some(
            client
                .query_opt(
                    "SELECT revision FROM pilot.messages WHERE id=$1 AND $2=ANY(contexts)",
                    &[source, &scope.context],
                )?
                .context(CHECK)?
                .get(0),
        )
    } else {
        None
    };
    let mut result = session_tools::dispatch(
        client,
        live,
        &scope.context,
        &scope.provider,
        session_tools::Call {
            action: "reply_context".into(),
            args,
            request_id: request,
            lease: None,
        },
        None,
    )?;
    let proof = Uuid::new_v4();
    let recipient = result["recipient"].as_str().context(CHECK)?;
    let sender = result["sender"].as_str();
    let notes: Option<Uuid> = result["recipient_notes_version"]
        .as_str()
        .map(str::parse)
        .transpose()?;
    let mut tx = client.transaction()?;
    lifecycle::current(&mut tx, scope.claim)?;
    tx.execute("INSERT INTO pilot.session_lookups(session_id,proof,recipient,sender,source,mail_revision,draft,draft_revision,notes_version)
        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9) ON CONFLICT(session_id) DO UPDATE SET
          proof=excluded.proof,recipient=excluded.recipient,sender=excluded.sender,source=excluded.source,
          mail_revision=excluded.mail_revision,draft=excluded.draft,draft_revision=excluded.draft_revision,
          notes_version=excluded.notes_version,expires=excluded.expires",
        &[&id,&hash(proof.as_bytes()),&recipient,&sender,&source,&revision,&draft,&version,&notes])?;
    tx.commit()?;
    result["proof"] = json!(proof);
    result
        .as_object_mut()
        .unwrap()
        .remove("recipient_notes_version");
    Ok(result)
}

#[derive(Deserialize)]
#[serde(untagged, deny_unknown_fields)]
enum Import {
    Upload {
        upload_id: String,
    },
    Attachment {
        message_id: String,
        attachment_id: String,
    },
}

fn import(client: &mut Client, live: &live::Live, scope: &Scope, args: Value) -> Result<Value> {
    let input = serde_json::from_value(args).map_err(|_| {
        anyhow::anyhow!("Provide upload_id alone, or both message_id and attachment_id")
    })?;
    match input {
        Import::Upload { upload_id } => {
            ensure!(
                upload_id.len() == 64 && upload_id.bytes().all(|b| b.is_ascii_hexdigit()),
                "Copy the 64-character hexadecimal upload_id from upload_list"
            );
            let (name, blob) = live.upload_snapshot(&scope.context, &upload_id)?;
            Ok(json!({"filename":name,"size":blob.size,"sha256":blob.sha256,"data":blob.data}))
        }
        Import::Attachment {
            message_id,
            attachment_id,
        } => {
            ensure!(
                attachment_id.len() == 64 && attachment_id.bytes().all(|b| b.is_ascii_hexdigit()),
                "Copy the 64-character hexadecimal attachment_id from mail_attachments"
            );
            let result = live.attachment_source(
                client,
                &scope.context,
                &message_id,
                json!({"attachment_id":attachment_id}),
            )?;
            ensure!(
                result["attachment_id"] == attachment_id,
                "Attachment changed"
            );
            let blob: crate::sandbox_wire::Blob =
                serde_json::from_value(json!({"data":result["data"],
                "size":result["size"],"sha256":result["sha256"]}))?;
            blob.verify()
                .context("Use an unchanged attachment up to 10 MiB")?;
            Ok(
                json!({"filename":result["filename"],"size":blob.size,"sha256":blob.sha256,"data":blob.data}),
            )
        }
    }
}

impl Sessions {
    #[allow(clippy::too_many_arguments)]
    pub(super) fn tool(
        &self,
        client: &mut Client,
        live: &live::Live,
        scope: &Scope,
        action: &str,
        mut args: Value,
        request: Uuid,
        proof: Option<Uuid>,
    ) -> Result<Value> {
        use super::super::{Edit, tasks};
        let claim = scope.claim;
        ensure!(
            !request.is_nil() && args.is_object() && action.len() <= 64,
            DENIED
        );
        let write = match action {
            "mail_search"
            | "mail_read"
            | "mail_thread"
            | "mail_backfill_status"
            | "mail_attachments"
            | "mail_attachment_read"
            | "mail_download_status"
            | "task_list"
            | "task_read"
            | "draft_list"
            | "draft_read"
            | "upload_list"
            | "upload_read"
            | "reply_context"
            | "project_list"
            | "project_read"
            | "calendar_events"
            | "calendar_availability"
            | "scheduling_windows"
            | "ledger_list"
            | "ledger_read"
            | "git_status"
            | "git_diff"
            | "workspace_status"
            | "workspace_import" => false,
            "task_create"
            | "task_update"
            | "task_project"
            | "draft_create"
            | "draft_edit"
            | "draft_discard"
            | "draft_request_send"
            | "recipient_notes_propose"
            | "mail_download_attachment"
            | "mail_backfill"
            | "mail_backfill_cancel"
            | "calendar_propose"
            | "ledger_propose"
            | "workspace_propose_export"
            | "git_checkpoint" => true,
            _ => bail!(DENIED),
        };
        ensure!(!write || !scope.readonly, "This session is read only");
        let gate = Guard { claim, proof };
        if write {
            let fingerprint = hash(&serde_json::to_vec(&(action, &args))?);
            let mut receipt = client.transaction()?;
            receipt.query_one(LOCK, &[])?;
            lifecycle::current(&mut receipt, claim)?;
            ensure!(receipt.query_one("SELECT EXISTS(SELECT FROM pilot.session_receipts WHERE request=$1)
                    OR (count(*) FILTER(WHERE created>clock_timestamp()-interval '8 hours')<2048 AND count(*) FILTER(WHERE created>clock_timestamp()-interval '1 minute')<60)
                FROM pilot.session_receipts WHERE session_id=$2", &[&request,&claim.lease])?.get::<_,bool>(0),
                "Session write limit reached. Wait before retrying.");
            let fresh = receipt.execute(
                "INSERT INTO pilot.session_receipts(request,session_id,operation,fingerprint)
                VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING",
                &[&request, &claim.lease, &action, &fingerprint],
            )?;
            receipt.commit()?;
            if fresh == 0 {
                let row = client
                    .query_opt(
                        "SELECT result FROM pilot.session_receipts
                  WHERE request=$1 AND session_id=$2 AND operation=$3 AND fingerprint=$4",
                        &[&request, &claim.lease, &action, &fingerprint],
                    )?
                    .context("Request ID reused with different scope or arguments")?;
                let outcome: Option<Value> = row.get(0);
                if let Some(result) = outcome {
                    if result.get("failed").is_some() {
                        bail!("Earlier request was rejected. Verify the current state.");
                    }
                    return Ok(result);
                }
                // A failed connection may have occurred after a domain write committed.
                bail!("Change outcome uncertain. Check current state before retrying.");
            }
        }
        let result = (|| -> Result<Value> {
            if matches!(action, "draft_create" | "recipient_notes_propose")
                || (action == "draft_edit" && args.get("body").is_some())
            {
                ensure!(
                    args.get("expected_sender").is_none() && args.get("version").is_none(),
                    CHECK
                );
                let row = client
                    .query_opt(
                        "SELECT sender,notes_version FROM pilot.session_lookups
                    WHERE session_id=$1 AND proof=$2 AND expires>clock_timestamp()",
                        &[&claim.lease, &hash(proof.context(CHECK)?.as_bytes())],
                    )?
                    .context(CHECK)?;
                if action == "draft_create" {
                    args["expected_sender"] =
                        json!(row.get::<_, Option<String>>(0).unwrap_or_default());
                }
                if action == "recipient_notes_propose" {
                    args["version"] = json!(row.get::<_, Option<Uuid>>(1));
                }
            }
            match action {
                "reply_context" => lookup(client, live, scope, request, args),
                "workspace_import" => import(client, live, scope, args),
                "workspace_propose_export" => self.export(client, scope, request, args),
                "workspace_status" => reviews::list(client, &scope.context, None),
                "git_checkpoint" => self.checkpoint(client, scope, request, args),
                "git_status" | "git_diff" => reviews::git_status(
                    client,
                    scope,
                    action,
                    args,
                    self.current()?.config.git_push_policy(),
                ),
                "task_project" => {
                    #[derive(Deserialize)]
                    #[serde(deny_unknown_fields)]
                    struct Assignment {
                        key: String,
                        revision: i64,
                        project: String,
                    }
                    let a: Assignment = serde_json::from_value(args)?;
                    let line = if a.project.is_empty() {
                        "unproject".into()
                    } else {
                        format!("project {}", a.project)
                    };
                    tasks::scoped_edit(
                        client,
                        &Edit {
                            request_id: request,
                            key: a.key,
                            revision: a.revision,
                            line,
                        },
                        Some(&scope.context),
                        Some(gate),
                    )
                }
                "project_list"
                | "project_read"
                | "calendar_availability"
                | "calendar_events"
                | "scheduling_windows"
                | "ledger_read"
                | "ledger_list" => catalog::read(client, scope, action, args),
                "mail_backfill" | "ledger_propose" | "calendar_propose" => {
                    catalog::propose(client, scope, action, request, args)
                }
                _ => session_tools::dispatch(
                    client,
                    live,
                    &scope.context,
                    &scope.provider,
                    session_tools::Call {
                        action: action.into(),
                        args,
                        request_id: request,
                        lease: None,
                    },
                    Some(gate),
                ),
            }
        })();
        if write {
            let outcome = match &result {
                Ok(value) => Some(value.clone()),
                Err(e) if e.is::<postgres::Error>() || e.is::<std::io::Error>() => None,
                Err(_) => Some(json!({"failed":true})),
            };
            client.execute(
                "UPDATE pilot.session_receipts SET result=$2 WHERE request=$1",
                &[&request, &outcome],
            )?;
        }
        self.authorize(client, claim, false)?;
        result
    }
}
