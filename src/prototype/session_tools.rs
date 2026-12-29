//! Model-facing operations have a separate socket per provider and context.
//! Never forward arbitrary reader requests or accept a caller-supplied scope.
//! Keep generated summaries out of both tool responses and search predicates.
use super::{Edit, db, live, policy::Policy, send, tasks};
use anyhow::{Context, Result, bail, ensure};
use db::{AUTO_REPLY_LINK, SENT_MAIL};
use postgres::Client;
use serde::Deserialize;
use serde_json::{Value, json};
use std::io::{BufRead, BufReader, Read};
use std::os::unix::fs::{DirBuilderExt, FileTypeExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::{fs, path::Path, time::Duration};
use uuid::Uuid;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Call {
    pub action: String,
    pub args: Value,
    pub request_id: Uuid,
    #[serde(default)]
    pub lease: Option<Uuid>,
}

pub(super) fn start(
    root: &Path,
    live: &live::Live,
    catalog: &[Policy],
    pool: db::Pool,
    sandbox: &live::sandbox::Sandbox,
    sessions: &super::sessions::Sessions,
) -> Result<()> {
    for provider in ["vibe", "codex"] {
        let dir = root.join(provider);
        if !dir.exists() {
            fs::DirBuilder::new().mode(0o700).create(&dir)?;
        }
        let meta = dir.symlink_metadata()?;
        ensure!(
            meta.is_dir() && meta.permissions().mode() & 0o077 == 0,
            "Session socket directories must be private"
        );
        // The socket directory outlives the service. Retire only the old
        // endpoint, without following links or touching conversation data.
        let retired = dir.join("briefing.sock");
        if retired
            .symlink_metadata()
            .is_ok_and(|m| m.file_type().is_socket())
        {
            fs::remove_file(retired)?;
        }
        for policy in catalog {
            let context = policy.name.clone();
            let path = dir.join(format!("{context}.sock"));
            if let Ok(meta) = path.symlink_metadata() {
                ensure!(meta.file_type().is_socket(), "Unexpected session path");
                fs::remove_file(&path)?;
            }
            if !sessions.legacy(&context)
                || !policy.has("Session")
                || (provider == "codex" && policy.gdpr_strict)
            {
                continue;
            }
            let listener = UnixListener::bind(&path)?;
            fs::set_permissions(&path, fs::Permissions::from_mode(0o600))?;
            let pool = pool.clone();
            let live = live.clone();
            let sandbox = sandbox.clone();
            std::thread::spawn(move || {
                for stream in listener.incoming().flatten() {
                    if handle(stream, &live, &pool, &context, provider, &sandbox).is_err() {
                        eprintln!("Interrupted session request");
                    }
                }
            });
        }
    }
    Ok(())
}

fn handle(
    mut stream: UnixStream,
    live: &live::Live,
    pool: &db::Pool,
    context: &str,
    provider: &str,
    sandbox: &live::sandbox::Sandbox,
) -> Result<()> {
    stream.set_read_timeout(Some(Duration::from_secs(5)))?;
    stream.set_write_timeout(Some(Duration::from_secs(5)))?;
    let mut line = Vec::new();
    BufReader::new(&stream)
        .take(256 * 1024)
        .read_until(b'\n', &mut line)?;
    ensure!(line.last() == Some(&b'\n'), "Invalid frame");
    let result = serde_json::from_slice::<Call>(&line)
        .map_err(anyhow::Error::from)
        .and_then(|call| {
            if call.action.starts_with("sandbox_") {
                ensure!(
                    provider == "codex" && !call.request_id.is_nil() && call.args.is_object(),
                    "Sandbox unavailable"
                );
                return sandbox.session(
                    context,
                    &call.action,
                    call.args,
                    call.request_id,
                    call.lease,
                );
            }
            ensure!(call.lease.is_none(), "Unexpected lease");
            dispatch(&mut *pool.get()?, live, context, provider, call, None)
        });
    let reply = match result {
        Ok(value) => json!({"result":value}),
        Err(e) if e.is::<serde_json::Error>() => json!({"error":"Invalid tool arguments"}),
        Err(e)
            if e.is::<postgres::Error>()
                || e.is::<std::io::Error>()
                || e.is::<r2d2_postgres::r2d2::Error>() =>
        {
            json!({"error":"Session operation unavailable. Refresh before retrying."})
        }
        Err(e) => json!({"error":e.to_string()}),
    };
    send(&mut stream, &reply)
}

const DEFAULT_LIMIT: u32 = 12;

// Check the untyped arguments before serde narrows the numbers. Both socket
// transports intentionally hide serde errors, which otherwise leaves callers
// guessing whether a negative, fractional or oversized value failed.
fn validate_numbers(action: &str, args: &Value) -> Result<()> {
    let integer = |name: &str, min: u64, max: u64, default: Option<u32>| -> Result<()> {
        let value = &args[name];
        if (value.is_null() && default.is_some())
            || value.as_u64().is_some_and(|n| (min..=max).contains(&n))
        {
            return Ok(());
        }
        // A caller can accidentally put private text in a numeric field.
        let mut message = format!("Invalid {name}. Expected an integer from {min} to {max}");
        if let Value::Number(n) = value {
            message.push_str(&format!(", received {n}"));
        }
        message.push('.');
        if let Some(n) = default {
            message.push_str(&format!(" Default is {n}."));
        }
        bail!(message)
    };
    match action {
        "mail_search" | "mail_thread" | "task_list" | "upload_list" => {
            integer("limit", 1, 30, Some(DEFAULT_LIMIT))?;
            integer("offset", 0, 100_000_000, Some(0))
        }
        "mail_read" => integer("offset", 0, u32::MAX.into(), Some(0)),
        // The text extractor retains at most 1 MiB of decoded output.
        "mail_attachment_read" | "upload_read" => integer("offset", 0, 1024 * 1024 - 1, Some(0)),
        "upload_bytes" => {
            integer("offset", 0, (1 << 53) - 1, Some(0))?;
            integer("byte_count", 1, 4096, None)
        }
        "task_create" if args["revision"].is_null() => Ok(()),
        "task_create" | "task_update" | "draft_edit" | "draft_discard" | "draft_request_send" => {
            integer("revision", 1, i64::MAX as u64, None)
        }
        _ => Ok(()),
    }
}

pub(super) fn dispatch(
    client: &mut Client,
    live: &live::Live,
    context: &str,
    provider: &str,
    call: Call,
    guard: Option<super::sessions::Guard>,
) -> Result<Value> {
    ensure!(super::db::context(client, context)?, "Context is archived");
    let Call {
        action,
        args,
        request_id,
        lease: _,
    } = call;
    ensure!(
        args.is_object() && !request_id.is_nil(),
        "Invalid session request"
    );
    if matches!(action.as_str(), "upload_bytes" | "upload_python") {
        ensure!(provider == "codex", "Raw uploads require Codex");
    }
    validate_numbers(&action, &args)?;
    match action.as_str() {
        "mail_backfill" | "mail_backfill_status" | "mail_backfill_cancel" => {
            live::backfill::session(client, context, &action, args, guard)
        }
        "mail_read" => read(client, live, context, serde_json::from_value(args)?),
        "mail_attachments"
        | "mail_attachment_read"
        | "mail_download_attachment"
        | "mail_download_status" => live.session_attachment(client, context, &action, args, guard),
        "upload_list" | "upload_read" | "upload_bytes" | "upload_python" => {
            let op: Upload = serde_json::from_value(json!({(action.as_str()):args}))?;
            let query = op.query(context)?;
            let result = live.source(json!({"uploads":query}))?;
            ensure!(db::context(client, context)?, "Context is archived");
            if let Some(problem) = result["problem"].as_str() {
                bail!("{problem}");
            }
            ensure!(
                result.get("data").is_none()
                    && match &op {
                        Upload::UploadList { .. } => result["items"].is_array(),
                        Upload::UploadBytes { byte_count, .. } => result["hex"]
                            .as_str()
                            .is_some_and(|s| s.len() <= 2 * usize::from(*byte_count)
                                && s.len() % 2 == 0
                                && s.bytes().all(|b| b.is_ascii_hexdigit())),
                        _ => result["text"].is_string() && result.get("hex").is_none(),
                    }
                    && (action == "upload_list" || result["upload_id"] == query["upload_id"]),
                "Unexpected upload response"
            );
            Ok(result)
        }
        "recipient_notes_propose" => live::drafts::notes::propose_notes(
            client,
            context,
            request_id,
            serde_json::from_value(args)?,
            guard,
        ),
        "reply_context" => {
            use live::drafts::contact;
            let ReplyContext {
                mut message_id,
                mut to,
                draft_id,
            } = serde_json::from_value(args)?;
            let draft;
            let identity = if let Some(id) = draft_id {
                ensure!(
                    message_id.is_none() && to.is_none(),
                    "Provide draft_id alone for an edit"
                );
                draft = client
                    .query_opt(
                        "SELECT d.source,d.recipient,d.sender FROM pilot.drafts d
                     JOIN pilot.draft_scope v ON v.id=d.id
                     WHERE v.context=$1 AND d.id=$2 AND d.state='ready'",
                        &[&context, &id],
                    )?
                    .context("Draft unavailable")?;
                message_id = draft.get(0);
                if message_id.is_none() {
                    to = draft.get(1);
                }
                contact::Identity::Draft(draft.get(2))
            } else {
                contact::Identity::Automatic
            };
            match (message_id, to) {
                (Some(id), None) => {
                    let mut reply = contact::for_reply(client, live, context, &id, identity)?;
                    reply["message"] = read(
                        client,
                        live,
                        context,
                        ReadMail {
                            message_id: id,
                            offset: None,
                        },
                    )?;
                    Ok(reply)
                }
                (None, Some(to)) => contact::for_recipient(client, live, context, &to, identity),
                _ => bail!("Provide exactly one of message_id, to or draft_id"),
            }
        }
        "mail_search" => search(client, live, context, serde_json::from_value(args)?, None),
        "mail_thread" => {
            let Thread {
                message_id,
                offset,
                limit,
            } = serde_json::from_value(args)?;
            search(
                client,
                live,
                context,
                Search {
                    offset,
                    limit,
                    ..Search::default()
                },
                Some(message_id),
            )
        }
        "task_list" => list_tasks(client, context, serde_json::from_value(args)?),
        "task_read" => {
            let Key { key } = serde_json::from_value(args)?;
            task(client, context, &key)
        }
        "task_create" => {
            let Create {
                title,
                parent,
                revision,
            } = serde_json::from_value(args)?;
            let (key, revision, op) = match (parent, revision) {
                (Some(key), Some(rev)) if rev > 0 => (key, rev, "subtask"),
                (None, None) => (context.to_owned(), 0, "new-task"),
                _ => bail!(
                    "For a subtask provide parent and its current revision. Omit both for a new task."
                ),
            };
            tasks::scoped_edit(
                client,
                &Edit {
                    request_id,
                    key,
                    revision,
                    line: format!("{op} {title}"),
                },
                Some(context),
                guard,
            )
        }
        "task_update" => {
            let Update {
                key,
                revision,
                action,
                value,
            } = serde_json::from_value(args)?;
            let line = match (action.as_str(), value.as_deref()) {
                ("done" | "reopen", None) => action,
                ("deadline" | "schedule", Some("")) => format!("{action} clear"),
                ("priority" | "deadline" | "schedule" | "note" | "item" | "check", Some(v)) => {
                    format!("{action} {v}")
                }
                _ => bail!("Invalid task update"),
            };
            tasks::scoped_edit(
                client,
                &Edit {
                    request_id,
                    key,
                    revision,
                    line,
                },
                Some(context),
                guard,
            )
        }
        "draft_create" | "draft_list" | "draft_read" | "draft_edit" | "draft_discard"
        | "draft_request_send" => {
            live::drafts::session(client, live, context, &action, args, request_id, guard)
        }
        _ => bail!("Unsupported session operation"),
    }
}

#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
struct Search {
    query: Option<String>,
    task: Option<String>,
    unread: Option<bool>,
    limit: Option<u32>,
    offset: Option<u32>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Thread {
    message_id: String,
    offset: Option<u32>,
    limit: Option<u32>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ReadMail {
    message_id: String,
    offset: Option<u32>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields, rename_all = "snake_case")]
#[allow(
    clippy::enum_variant_names,
    reason = "Variant names serialize to the public tool protocol"
)]
enum Upload {
    UploadList {
        offset: Option<u32>,
        limit: Option<u32>,
    },
    UploadRead {
        upload_id: String,
        offset: Option<u32>,
        encoding: Option<String>,
    },
    UploadBytes {
        upload_id: String,
        offset: Option<u64>,
        byte_count: u16,
    },
    UploadPython {
        upload_id: String,
        code: String,
    },
}

impl Upload {
    fn query(&self, context: &str) -> Result<Value> {
        let (id, mut query) = match self {
            Upload::UploadList { offset, limit } => {
                let (limit, offset) = page(*limit, *offset);
                return Ok(json!({"context":context,"offset":offset,"limit":limit}));
            }
            Upload::UploadRead {
                upload_id,
                offset,
                encoding,
            } => {
                let mut data = json!({"offset":offset.unwrap_or_default()});
                if let Some(codec) = encoding {
                    ensure!(
                        !codec.is_empty()
                            && codec.len() <= 32
                            && codec
                                .bytes()
                                .all(|b| b.is_ascii_alphanumeric() || b == b'-'),
                        "Invalid encoding. Use a supported encoding name such as utf-8 or windows-1252."
                    );
                    data["encoding"] = json!(codec);
                }
                (upload_id, data)
            }
            Upload::UploadBytes {
                upload_id,
                offset,
                byte_count,
            } => (
                upload_id,
                json!({"offset":offset.unwrap_or_default(),"byte_count":byte_count}),
            ),
            Upload::UploadPython { upload_id, code } => {
                ensure!(
                    !code.trim().is_empty() && code.len() <= 8000 && !code.contains('\0'),
                    "Provide nonblank Python code of at most 8000 UTF-8 bytes without NUL characters."
                );
                (upload_id, json!({"offset":0,"code":code}))
            }
        };
        ensure!(
            id.len() == 64 && id.bytes().all(|b| matches!(b,b'0'..=b'9'|b'a'..=b'f')),
            "Copy the 64-character lowercase hexadecimal upload_id from upload_list."
        );
        query["context"] = json!(context);
        query["upload_id"] = json!(id);
        Ok(query)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ReplyContext {
    message_id: Option<String>,
    to: Option<String>,
    draft_id: Option<Uuid>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct List {
    query: Option<String>,
    status: Option<String>,
    limit: Option<u32>,
    offset: Option<u32>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Key {
    key: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Create {
    title: String,
    parent: Option<String>,
    revision: Option<i64>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Update {
    key: String,
    revision: i64,
    action: String,
    value: Option<String>,
}

fn page(limit: Option<u32>, offset: Option<u32>) -> (i64, i64) {
    (
        limit.unwrap_or(DEFAULT_LIMIT).into(),
        offset.unwrap_or_default().into(),
    )
}

fn results(rows: Vec<postgres::Row>, limit: i64, offset: i64) -> Value {
    let next = (rows.len() as i64 > limit).then_some(offset + limit);
    let items = rows
        .iter()
        .take(limit as usize)
        .map(|row| row.get::<_, Value>(0))
        .collect::<Vec<_>>();
    json!({"items":items, "next_offset":next})
}

fn search(
    client: &mut Client,
    live: &live::Live,
    context: &str,
    search: Search,
    thread: Option<String>,
) -> Result<Value> {
    let (limit, offset) = page(search.limit, search.offset);
    let task = search.task.as_deref().map(tasks::number).transpose()?;
    let text = search.query.unwrap_or_default();
    let matches = live.search(0, text.clone(), None, false)?.matches;
    let rows=client.query(
        &format!("SELECT jsonb_build_object('message_id',m.id,'from',m.headers->>'from','date',m.headers->>'date',
        'subject',m.headers->>'subject','seen',(m.headers->>'seen')::boolean,
        'task','PILOT-'||i.number)
        FROM pilot.messages m JOIN pilot.sources s ON s.message_id=m.id
        LEFT JOIN ({SENT_MAIL}) sent ON sent.external_id=s.external_id AND sent.sender=s.sender
        LEFT JOIN pilot.issues i ON m.issue_id=i.id AND NOT i.external_origin AND i.context=$1
            AND NOT ({AUTO_REPLY_LINK})
        WHERE $1=ANY(m.contexts) AND s.uid IS NOT NULL AND NOT s.suppressed AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
        AND ($2::text IS NULL OR m.thread_id=(SELECT t.thread_id FROM pilot.messages t
            JOIN pilot.sources ts ON ts.message_id=t.id WHERE t.id=$2 AND $1=ANY(t.contexts)
            AND ts.uid IS NOT NULL AND NOT ts.suppressed AND coalesce(t.disposition,'') NOT IN ('ignore','ignore-sender')))
        AND ($3::bigint IS NULL OR i.number=$3)
        AND ($4::boolean IS NULL OR (m.headers->>'seen')::boolean <> $4)
        AND ($5='' OR s.external_id=ANY($6) OR strpos(lower(concat_ws(' ',m.id,m.headers->>'from',m.headers->>'to',
        m.headers->>'cc',m.headers->>'subject',m.message_note)),lower($5))>0)
        ORDER BY m.sent_at DESC,m.id LIMIT $7 OFFSET $8"),
        &[&context,&thread,&task,&search.unread,&text,&matches,&(limit+1),&offset])?;
    Ok(results(rows, limit, offset))
}

fn read(client: &mut Client, live: &live::Live, context: &str, mail: ReadMail) -> Result<Value> {
    // Recheck the revision and visibility after the mailbox adapter has decoded MIME.
    let id = mail.message_id;
    // Use the receipt for the current note, even after processing. Editing
    // the note leaves the original message disposition unchanged.
    let sql=&format!("SELECT m.revision,jsonb_build_object('message_id',m.id,'from',m.headers->>'from','to',m.headers->>'to',
        'cc',m.headers->>'cc','date',m.headers->>'date','subject',m.headers->>'subject',
        'task','PILOT-'||i.number,'seen',(m.headers->>'seen')::boolean,
        'user_annotation',CASE WHEN m.message_note IS NOT NULL THEN jsonb_build_object(
            'author','user','instruction',m.message_note,
            'action',(SELECT c.result->>'action' FROM pilot.instructions n JOIN pilot.commands c ON c.id=n.id
                      WHERE n.message_id=m.id AND n.note=m.message_note
                      ORDER BY (n.consumed_at IS NULL) DESC,n.created_at DESC LIMIT 1))
        END)
        FROM pilot.messages m JOIN pilot.sources s ON m.id=s.message_id
        LEFT JOIN ({SENT_MAIL}) sent ON sent.external_id=s.external_id AND sent.sender=s.sender
        LEFT JOIN pilot.issues i ON i.id=m.issue_id AND NOT i.external_origin AND i.context=$2
            AND NOT ({AUTO_REPLY_LINK})
        WHERE m.id=$1 AND $2=ANY(m.contexts) AND s.uid IS NOT NULL AND NOT s.suppressed
        AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')");
    let before = client
        .query_opt(sql.as_str(), &[&id, &context])?
        .context("Message unavailable")?;
    let content = live.bodies(client, vec![id.clone()], live::reader::BodyView::Original)?;
    let after = client
        .query_opt(sql.as_str(), &[&id, &context])?
        .context("Message unavailable")?;
    ensure!(
        before.get::<_, i64>(0) == after.get::<_, i64>(0),
        "Message changed. Refresh mail."
    );
    let mut result: Value = after.get(1);
    let text = content[0].as_str().context("Mail body unavailable")?;
    let offset = mail.offset.unwrap_or_default() as usize;
    let mut chars = text.chars().skip(offset);
    let body: String = chars.by_ref().take(12000).collect();
    result["next_offset"] = json!(chars.next().map(|_| offset + 12000));
    result["body"] = json!(body);
    Ok(result)
}

fn list_tasks(client: &mut Client, context: &str, list: List) -> Result<Value> {
    let (limit, offset) = page(list.limit, list.offset);
    let completed = match list.status.as_deref().unwrap_or("open") {
        "open" => Some(false),
        "completed" => Some(true),
        "all" => None,
        _ => bail!("Invalid status. Use open, completed or all. Default is open."),
    };
    let q = list.query.unwrap_or_default();
    ensure!(q.len() <= 1024, "Use a query of at most 1024 UTF-8 bytes.");
    let rows = client.query(
        "SELECT jsonb_build_object('key','PILOT-'||i.number,'title',i.title,'priority',i.priority,
        'deadline',i.deadline,'scheduled',i.scheduled,'completed',i.completed,'revision',i.revision,
        'parent','PILOT-'||p.number,'project',i.project)
        FROM pilot.issues i LEFT JOIN pilot.issues p ON i.parent_id=p.id AND p.context=$1
        WHERE i.context=$1 AND NOT i.external_origin AND i.merged_into IS NULL AND ($2::boolean IS NULL OR i.completed=$2)
        AND strpos(lower(concat_ws(' ',i.title,i.note,'PILOT-'||i.number)),lower($3))>0
        ORDER BY i.completed,i.priority,i.deadline NULLS LAST,i.number LIMIT $4 OFFSET $5",
        &[&context, &completed, &q, &(limit + 1), &offset],
    )?;
    Ok(results(rows, limit, offset))
}

fn task(client: &mut Client, context: &str, key: &str) -> Result<Value> {
    Ok(client.query_opt(&format!("SELECT jsonb_build_object('key','PILOT-'||i.number,'title',i.title,
        'priority',i.priority,'deadline',i.deadline,'scheduled',i.scheduled,
        'completed',i.completed,'revision',i.revision,'project',i.project,'parent','PILOT-'||p.number,
        'note',i.note,'checklist',i.checklist,
        'messages',ARRAY(SELECT m.id FROM pilot.messages m JOIN pilot.sources s ON s.message_id=m.id
            LEFT JOIN ({SENT_MAIL}) sent ON sent.external_id=s.external_id AND sent.sender=s.sender
            WHERE m.issue_id=i.id AND NOT ({AUTO_REPLY_LINK}) AND $1=ANY(m.contexts) AND s.uid IS NOT NULL AND NOT s.suppressed
            AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender') ORDER BY m.sent_at DESC LIMIT 30))
        FROM pilot.issues i LEFT JOIN pilot.issues p ON p.id=i.parent_id AND p.context=$1
        WHERE i.context=$1 AND NOT i.external_origin AND i.merged_into IS NULL AND i.number=$2"),&[&context,&tasks::number(key)?])?
        .context("Task unavailable")?.get(0))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn list_tools_report_the_field_range_value_and_default() {
        assert_eq!(page(None, None), (12, 0));
        for action in ["task_list", "mail_search", "mail_thread", "upload_list"] {
            validate_numbers(action, &json!({})).unwrap();
            validate_numbers(action, &json!({"limit":1,"offset":0})).unwrap();
            validate_numbers(action, &json!({"limit":30,"offset":100_000_000})).unwrap();
            for value in [-1, 0, 31, 100, i64::MAX] {
                let error = validate_numbers(action, &json!({"limit":value})).unwrap_err();
                assert_eq!(
                    error.to_string(),
                    format!(
                        "Invalid limit. Expected an integer from 1 to 30, received {value}. Default is 12."
                    )
                );
            }
            for value in [-1, 100_000_001] {
                let error = validate_numbers(action, &json!({"offset":value})).unwrap_err();
                assert_eq!(
                    error.to_string(),
                    format!(
                        "Invalid offset. Expected an integer from 0 to 100000000, received {value}. Default is 0."
                    )
                );
            }
        }
    }

    #[test]
    fn numeric_errors_do_not_reflect_untrusted_text_or_objects() {
        for value in [
            json!("private"),
            json!({"private":1}),
            json!(["private"]),
            json!(true),
        ] {
            let error = validate_numbers("task_list", &json!({"limit":value})).unwrap_err();
            assert_eq!(
                error.to_string(),
                "Invalid limit. Expected an integer from 1 to 30. Default is 12."
            );
        }
        assert!(validate_numbers("task_list", &json!({"limit":1.5})).is_err());
    }

    #[test]
    fn byte_text_and_body_offsets_use_their_own_bounds() {
        for (action, maximum) in [
            ("upload_bytes", (1_u64 << 53) - 1),
            ("upload_read", 1_048_575),
            ("mail_attachment_read", 1_048_575),
            ("mail_read", u32::MAX.into()),
        ] {
            let mut args = json!({"offset":maximum});
            if action == "upload_bytes" {
                args["byte_count"] = json!(4096);
            }
            validate_numbers(action, &args).unwrap();
            args["offset"] = json!(maximum + 1);
            let error = validate_numbers(action, &args).unwrap_err();
            assert!(
                error
                    .to_string()
                    .contains(&format!("offset. Expected an integer from 0 to {maximum}"))
            );
        }
        validate_numbers("upload_bytes", &json!({"byte_count":1})).unwrap();
        for args in [
            json!({}),
            json!({"byte_count":0}),
            json!({"byte_count":4097}),
        ] {
            let error = validate_numbers("upload_bytes", &args).unwrap_err();
            assert!(
                error
                    .to_string()
                    .contains("byte_count. Expected an integer from 1 to 4096")
            );
            assert!(!error.to_string().contains("Default"));
        }
    }

    #[test]
    fn a_revision_is_optional_only_for_new_tasks() {
        validate_numbers("task_create", &json!({})).unwrap();
        for action in [
            "task_create",
            "task_update",
            "draft_edit",
            "draft_discard",
            "draft_request_send",
        ] {
            validate_numbers(action, &json!({"revision":1})).unwrap();
            assert!(validate_numbers(action, &json!({"revision":0})).is_err());
            assert!(validate_numbers(action, &json!({"revision":u64::MAX})).is_err());
            if action != "task_create" {
                assert!(validate_numbers(action, &json!({})).is_err());
            }
        }
    }
}
