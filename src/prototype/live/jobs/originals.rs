//! Task evidence is rebuilt at dispatch and commit under the routing lock.
//! Primary bodies stay in Maildir. Only the worker gets the verified locator.
use super::{AUTO_REPLY_LINK, Context, Result, SENT_MAIL, Transaction, Uuid, Value};

pub(super) fn messages(
    tx: &mut Transaction,
    id: Uuid,
    context: &str,
    notes: &Value,
    route: Option<&str>,
) -> Result<Vec<Value>> {
    let note_ids = notes
        .as_array()
        .context("Missing task instructions")?
        .iter()
        .map(|n| {
            Ok(n["id"]
                .as_str()
                .context("Missing instruction ID")?
                .parse::<Uuid>()?)
        })
        .collect::<Result<Vec<_>>>()?;
    // Keep an annotated message even when its thread has many newer replies.
    // Only the position in the notes array crosses the model boundary. The
    // fingerprint also covers IMAP text beyond the worker's excerpt limit.
    let rows = tx.query(
        &format!(
            "SELECT m.id IS NOT DISTINCT FROM $4::text, jsonb_build_object(
                'source',CASE WHEN sl.message_id IS NULL THEN 'mail' ELSE 'slack' END,
                'date',m.headers->>'date','subject',m.headers->>'subject',
                'revision',m.revision,'fingerprint',m.fingerprint,
                'notes',CASE WHEN n.id IS NULL THEN '[]'::jsonb
                    ELSE jsonb_build_array(array_position($3::uuid[],n.id)-1) END)
             || CASE WHEN sl.message_id IS NOT NULL THEN jsonb_build_object('posts',sl.posts)
                     WHEN a.message_id IS NOT NULL THEN jsonb_build_object(
                         'body',left(a.body,9001),
                         'markup',CASE WHEN a.details->'use_html'='true'::jsonb
                             AND octet_length(a.details->>'markup')<=65536
                             THEN a.details->>'markup' END)
                     ELSE jsonb_build_object('key',s.local_key) END
             FROM pilot.messages m
             LEFT JOIN pilot.sources s ON s.message_id=m.id
             LEFT JOIN pilot.account_messages a ON a.message_id=m.id
             LEFT JOIN pilot.slack_threads sl ON sl.message_id=m.id
             LEFT JOIN pilot.instructions n ON n.message_id=m.id AND n.issue_id=$1
                 AND n.consumed_at IS NULL AND n.id=ANY($3::uuid[])
             LEFT JOIN ({SENT_MAIL}) sent ON sent.external_id=s.external_id AND sent.sender=s.sender
             WHERE m.issue_id=$1 AND $2=ANY(m.contexts)
                 AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
                 AND NOT ({AUTO_REPLY_LINK})
                 AND ((sl.posts<>'[]' AND NOT sl.archive_only) OR
                     (s.routed AND NOT s.suppressed AND s.fingerprint=m.fingerprint
                       AND (s.uid IS NOT NULL OR (a.message_id IS NOT NULL AND NOT s.archive_only))))
             ORDER BY (m.id IS NOT DISTINCT FROM $4::text) DESC,n.id IS NULL,m.sent_at DESC,m.id LIMIT 8"
        ),
        &[&id, &context, &note_ids, &route],
    )?;
    if route.is_some() && !rows.first().is_some_and(|row| row.get::<_, bool>(0)) {
        // A missing or no longer permitted original cannot be replaced by
        // another message in its thread, even when there was no note.
        return Ok(vec![]);
    }
    Ok(rows
        .iter()
        .map(|row| {
            let mut source: Value = row.get(1);
            if row.get::<_, bool>(0) {
                source["inspect_attachments"] = Value::Bool(true);
            }
            source
        })
        .collect())
}
