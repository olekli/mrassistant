use super::*;

// Session mail operations use exact, visible primary-mail sources. Never take
// a Maildir key or fingerprint from a tool caller.
pub(super) const SESSION_SOURCE: &str = "SELECT s.local_key,s.fingerprint,m.revision
    FROM pilot.messages m JOIN pilot.sources s ON s.message_id=m.id
    WHERE m.id=$1 AND $2=ANY(m.contexts) AND s.uid IS NOT NULL AND NOT s.suppressed
    AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')";

#[derive(PartialEq)]
pub(super) struct Source {
    pub key: String,
    pub fingerprint: String,
    pub revision: i64,
}

pub(super) fn original(client: &mut Client, context: &str, id: &str) -> Result<Source> {
    let row = client
        .query_opt(SESSION_SOURCE, &[&id, &context])?
        .context("Message unavailable")?;
    Ok(Source {
        key: row.get(0),
        fingerprint: row.get(1),
        revision: row.get(2),
    })
}

// Keep display-only link references out of correspondence and model input.
pub(in super::super) enum BodyView {
    Original,
    Reader { details: bool },
}

pub(in super::super) struct Search {
    pub offset: usize,
    pub text: String,
    pub context: Option<String>,
    pub matches: Vec<String>,
    pub external: bool,
}

impl Live {
    /// Only the isolated runner or a leased workspace can import a complete upload.
    pub(in super::super) fn upload_snapshot(
        &self,
        context: &str,
        id: &str,
    ) -> Result<(String, crate::sandbox_wire::Blob)> {
        let mut value =
            self.source(json!({"upload_snapshot":{"context":context,"upload_id":id}}))?;
        ensure!(
            value["problem"] != "oversized",
            "Each input must fit in 10 MiB"
        );
        ensure!(
            value["upload_id"] == id,
            "Upload changed. List uploads again."
        );
        let name = value["filename"]
            .as_str()
            .filter(|n| {
                !n.is_empty()
                    && n.len() <= 255
                    && !n.contains(['/', '\\'])
                    && !n.chars().any(char::is_control)
            })
            .context("Invalid upload name")?
            .to_owned();
        let blob = crate::sandbox_wire::Blob {
            size: value["size"]
                .as_u64()
                .context("Missing upload size")?
                .try_into()?,
            sha256: value["sha256"]
                .as_str()
                .context("Missing upload digest")?
                .to_owned(),
            data: serde_json::from_value(value["data"].take())?,
        };
        blob.verify()?;
        Ok((name, blob))
    }

    // The adapter has read-only mounts for mail and context files. Build
    // requests here in the state service, never forward raw session arguments.
    pub(in super::super) fn source(&self, request: Value) -> Result<Value> {
        let mut stream =
            UnixStream::connect(self.dir.join("source.sock")).context("Mail reader unavailable")?;
        stream.set_read_timeout(Some(Duration::from_secs(12)))?;
        stream.set_write_timeout(Some(Duration::from_secs(5)))?;
        send(&mut stream, &request)?;
        let mut reply: Value = serde_json::from_slice(&read_frame(&stream)?)?;
        reply
            .get_mut("result")
            .map(Value::take)
            .context("Mail source unavailable")
    }

    pub(in super::super) fn search(
        &self,
        offset: usize,
        text: String,
        context: Option<String>,
        external: bool,
    ) -> Result<Search> {
        ensure!(
            text.len() <= 1024 && !text.chars().any(char::is_control),
            "Use a query of at most 1024 UTF-8 bytes without control characters."
        );
        ensure!(
            offset <= 100_000_000,
            "Invalid offset. Expected an integer from 0 to 100000000, received {offset}. Default is 0."
        );
        let matches = if text.is_empty() || text.starts_with("thread:") {
            vec![]
        } else {
            serde_json::from_value(self.source(json!({"phrase":text}))?)?
        };
        Ok(Search {
            offset,
            text,
            context,
            matches,
            external,
        })
    }

    pub(in super::super) fn bodies(
        &self,
        client: &mut Client,
        ids: Vec<String>,
        view: BodyView,
    ) -> Result<Value> {
        let (preview, details) = match view {
            BodyView::Original => (false, false),
            BodyView::Reader { details } => (true, details),
        };
        ensure!(!details || ids.len() == 1, "Select one message");
        ensure!(!ids.is_empty() && ids.len() <= 64, "Choose 1–64 messages");
        let rows = client.query(
            "SELECT s.local_key,s.fingerprint,m.revision,m.id,
                CASE WHEN $2 THEN a.details ELSE to_jsonb(a.body) END
            FROM unnest($1::text[]) WITH ORDINALITY t(id,position)
            JOIN pilot.messages m ON m.id=t.id JOIN pilot.sources s ON s.message_id=m.id
            LEFT JOIN pilot.account_messages a ON a.message_id=m.id
            WHERE coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender') AND NOT s.suppressed
            ORDER BY t.position",
            &[&ids, &details],
        )?;
        ensure!(rows.len() == ids.len(), "Visibility changed. Refresh mail");
        // A task can contain both primary and additional-account messages.
        // Send only primary Maildir references to the local source adapter.
        let mut sources = Vec::new();
        let mut result = Vec::with_capacity(rows.len());
        for row in &rows {
            let cached: Option<Value> = row.get(4);
            if cached.is_none() {
                sources.push(json!([row.get::<_, &str>(0), row.get::<_, &str>(1)]));
            }
            result.push(cached.unwrap_or(Value::Null));
        }
        if !sources.is_empty() {
            let raw =
                self.source(json!({"sources":sources,"details":details,"preview":preview}))?;
            let originals = raw.as_array().context("Mail source unavailable")?;
            ensure!(originals.len() == sources.len(), "Mail source changed");
            for (dest, original) in result.iter_mut().filter(|v| v.is_null()).zip(originals) {
                *dest = original.clone();
            }
        }
        let revisions = rows.iter().map(|r| r.get::<_, i64>(2)).collect::<Vec<_>>();
        let valid: i64 = client
            .query_one(
                "SELECT count(*) FROM unnest($1::text[],$2::bigint[]) t(id,rev)
            JOIN pilot.messages m ON m.id=t.id AND m.revision=t.rev",
                &[&ids, &revisions],
            )?
            .get(0);
        ensure!(valid == ids.len() as i64, "Mail changed. Refresh mail");
        Ok(Value::Array(result))
    }
}

pub(in super::super) fn page(tx: &mut Transaction, search: Search) -> Result<Page> {
    let total: i64;
    let ids;
    let offset = search.offset as i64;
    let text = &search.text;
    let external = search.external;
    // Restrict both the page and its count to assigned memberships. The
    // snapshot still carries task, ledger and triage rows from all contexts.
    let context = &search.context;
    if let Some(thread) = text.strip_prefix("thread:") {
        let id = thread
            .parse::<Uuid>()
            .context("Use :thread on a selected message")?;
        let row=tx.query_one("SELECT count(*),coalesce((array_agg(id ORDER BY sent_at DESC,id))[$2::bigint+1:$2::bigint+80],ARRAY[]::text[])
            FROM pilot.readable_messages WHERE thread_id=$1
            AND ($3 OR (id NOT LIKE 'slack:%' AND id NOT LIKE 'imap:%'))
            AND ($4::text IS NULL OR contexts @> ARRAY[$4])",&[&id,&offset,&external,context])?;
        total = row.get(0);
        ids = row.get(1);
    } else if text.is_empty() {
        total = tx
            .query_one(
                "SELECT count(*) FROM pilot.readable_messages
            WHERE ($1 OR (id NOT LIKE 'slack:%' AND id NOT LIKE 'imap:%'))
            AND ($2::text IS NULL OR contexts @> ARRAY[$2])",
                &[&external, context],
            )?
            .get(0);
        ids = tx
            .query(
                "SELECT id FROM pilot.readable_messages
            WHERE ($2 OR (id NOT LIKE 'slack:%' AND id NOT LIKE 'imap:%'))
            AND ($3::text IS NULL OR contexts @> ARRAY[$3])
            ORDER BY sent_at DESC,id LIMIT 80 OFFSET $1",
                &[&offset, &external, context],
            )?
            .into_iter()
            .map(|r| r.get(0))
            .collect();
    } else {
        let row=tx.query_one("WITH matches AS (
            SELECT m.id,m.sent_at FROM pilot.readable_messages m
            LEFT JOIN pilot.sources s ON s.message_id=m.id LEFT JOIN pilot.issues i ON m.issue_id=i.id
            LEFT JOIN pilot.slack_threads sl ON sl.message_id=m.id
            LEFT JOIN pilot.account_messages a ON a.message_id=m.id
            WHERE ($4 OR (sl.message_id IS NULL AND a.message_id IS NULL))
            AND ($5::text IS NULL OR m.contexts @> ARRAY[$5]) AND (
                (m.disposition IS DISTINCT FROM 'ignore' AND (s.external_id=ANY($1)
                    OR strpos(lower(a.body),lower($2))>0
                    OR (sl.message_id IS NOT NULL AND (
                        strpos(lower(concat_ws(' ', 'Slack',sl.metadata->>'workspace',sl.metadata->>'conversation',
                            sl.metadata->>'reason')),lower($2))>0 OR EXISTS(
                        SELECT FROM jsonb_array_elements(sl.posts) p
                        WHERE strpos(lower(concat_ws(' ',p->>'author',p->>'text')),lower($2))>0)))))
                OR strpos(lower(concat_ws(' ',m.id,m.headers->>'from',m.headers->>'to',m.headers->>'cc',
                 m.headers->>'subject',m.headers->>'date',m.headers->>'summary',array_to_string(m.contexts,' '),
                 'PILOT-'||i.number,m.message_note,to_char(to_timestamp(m.sent_at),'YYYY-MM-DD'))),lower($2))>0))
            SELECT count(*),ARRAY(SELECT id FROM matches ORDER BY sent_at DESC,id LIMIT 80 OFFSET $3) FROM matches",
            &[&search.matches,&text,&offset,&external,context])?;
        total = row.get(0);
        ids = row.get(1);
    }
    Ok(Page {
        generation: generation(tx)?,
        compact: true,
        total: total as usize,
        offset: search.offset,
        query: search.text,
        context: search.context,
        context_filter: true,
        ids,
    })
}
