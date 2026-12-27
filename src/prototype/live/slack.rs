//! Only the adapter may ingest Slack. One durable message represents the
//! conversation rooted at (workspace, channel, thread_ts), with an independent
//! review cursor for new replies. Slack never enters the mailbox inventory.
use super::*;
use chrono::{DateTime, Utc};
use serde::Serialize;

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Thread {
    workspace_id: String,
    workspace: String,
    channel_id: String,
    conversation: String,
    thread_ts: String,
    posts: Vec<Post>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Post {
    ts: String,
    user_id: String,
    author: String,
    text: String,
    own: bool,
}

// Floating-point timestamps would break identity and change detection.
fn instant(ts: &str) -> Result<DateTime<Utc>> {
    let (seconds, micros) = ts.split_once('.').context("Invalid Slack timestamp")?;
    ensure!(
        seconds.len() == 10
            && micros.len() == 6
            && seconds
                .bytes()
                .chain(micros.bytes())
                .all(|b| b.is_ascii_digit()),
        "Invalid Slack timestamp"
    );
    DateTime::from_timestamp(seconds.parse()?, micros.parse::<u32>()? * 1000)
        .context("Invalid Slack time")
}

fn label(value: &str) -> bool {
    !value.trim().is_empty() && value.len() <= 512 && !value.chars().any(char::is_control)
}

fn identifier(value: &str) -> bool {
    (1..=64).contains(&value.len()) && value.bytes().all(|b| b.is_ascii_alphanumeric())
}

impl Thread {
    fn validate(&self) -> Result<()> {
        ensure!(
            identifier(&self.workspace_id)
                && identifier(&self.channel_id)
                && label(&self.workspace)
                && label(&self.conversation)
                && self.posts.len() <= 100
                && self.posts.iter().map(|p| p.text.len()).sum::<usize>() <= 65536,
            "Invalid Slack conversation"
        );
        let mut previous = instant(&self.thread_ts)?.timestamp_micros() - 1;
        for post in &self.posts {
            let at = instant(&post.ts)?.timestamp_micros();
            ensure!(
                at > previous
                    && label(&post.author)
                    && (post.user_id.is_empty() || identifier(&post.user_id))
                    && !post
                        .text
                        .chars()
                        .any(|c| c.is_control() && !matches!(c, '\n' | '\t')),
                "Invalid Slack post"
            );
            previous = at;
        }
        Ok(())
    }

    fn metadata(&self) -> Value {
        let reason = if self.conversation.starts_with('@') {
            "Direct message"
        } else if self.posts.len() > 1 {
            "Channel thread"
        } else {
            "Channel post"
        };
        json!({"workspace":self.workspace,"conversation":self.conversation,"reason":reason,
               "post_count":self.posts.len(),"posts":[]})
    }
}

fn targets(tx: &mut Transaction, workspace: &str, channel: &str) -> Result<Vec<String>> {
    Ok(tx
        .query(
            "SELECT s.context FROM pilot.slack_subscriptions s
                 JOIN pilot.contexts c ON c.name=s.context
                 WHERE s.workspace_id=$1 AND s.channel_id=$2 AND NOT c.archived AND c.triage_enabled
                 ORDER BY s.context",
            &[&workspace, &channel],
        )?
        .into_iter()
        .map(|r| r.get(0))
        .collect())
}

pub(super) fn ingest(tx: &mut Transaction, row: Thread) -> Result<Value> {
    row.validate()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    let subscribed = targets(tx, &row.workspace_id, &row.channel_id)?;
    if subscribed.is_empty() {
        // The user may have unsubscribed while the adapter was fetching.
        return Ok(json!(false));
    }
    let id = format!(
        "slack:{}:{}:{}",
        row.workspace_id, row.channel_id, row.thread_ts
    );
    let hash = digest(&row)?;
    let old = tx.query_opt(
        "SELECT m.fingerprint,m.thread_id,m.contexts,m.reviewed_contexts,
                m.issue_id IS NOT NULL AS linked,m.disposition,sl.manual,sl.latest_incoming
         FROM pilot.slack_threads sl JOIN pilot.messages m ON m.id=sl.message_id
         WHERE m.id=$1 FOR UPDATE",
        &[&id],
    )?;
    if old.as_ref().is_some_and(|r| {
        r.get::<_, &str>("fingerprint") == hash
            || r.get::<_, Option<&str>>("disposition") == Some("ignore")
    }) {
        return Ok(json!(false));
    }
    if row.posts.is_empty() && old.is_none() {
        return Ok(json!(false));
    }
    let latest = row
        .posts
        .iter()
        .rev()
        .find(|p| !p.own)
        .map(|p| instant(&p.ts))
        .transpose()?
        .map_or(0, |time| time.timestamp_micros());
    let previous = old
        .as_ref()
        .map_or(0, |r| r.get::<_, i64>("latest_incoming"));
    // An edit, replay, own response or deletion must not reopen an acknowledged
    // thread. Retain the high water mark even on deletion.
    let arrived = latest > previous;
    let high_water = latest.max(previous);
    let mut contexts = subscribed;
    let mut reviewed = Vec::<String>::new();
    if let Some(old) = &old {
        if old.get::<_, bool>("manual") || old.get::<_, bool>("linked") || !arrived {
            contexts = old.get("contexts");
        }
        if !arrived {
            reviewed = old.get("reviewed_contexts");
        }
    }
    if latest == 0 {
        reviewed = contexts.clone();
    }
    let seen = contexts.iter().all(|c| reviewed.contains(c));
    let last = row.posts.last();
    let time = instant(last.map_or(&row.thread_ts, |p| &p.ts))?;
    let subject = last
        .map(|p| {
            p.text
                .split_whitespace()
                .collect::<Vec<_>>()
                .join(" ")
                .chars()
                .take(350)
                .collect::<String>()
        })
        .unwrap_or_default();
    let mail = json!({
        "id":id,"fingerprint":hash,"timestamp":time.timestamp(),
        "from":last.map_or("", |p| &p.author), "to":"", "cc":"",
        "date":time.to_rfc2822(),"subject":subject,"summary":"","seen":seen
    });
    let posts = row
        .posts
        .iter()
        .map(|p| {
            let time = instant(&p.ts)?.format("%m-%d %H:%M UTC").to_string();
            Ok(json!({"author":p.author, "text":p.text, "own":p.own, "time":time}))
        })
        .collect::<Result<Vec<_>>>()?;
    let metadata = row.metadata();
    let posts = Value::Array(posts);
    if let Some(old) = old {
        if old.get::<_, Vec<String>>("contexts") != contexts {
            tx.execute(
                "UPDATE pilot.threads SET contexts=$2 WHERE id=$1",
                &[&old.get::<_, Uuid>("thread_id"), &contexts],
            )?;
        }
        tx.execute(
            "UPDATE pilot.messages SET fingerprint=$2,headers=$3,sent_at=$4,contexts=$5,
             reviewed_contexts=$6,revision=revision+1,
             disposition=CASE WHEN $7 THEN NULL ELSE disposition END,
             reviewed_at=CASE WHEN $7 THEN NULL ELSE reviewed_at END WHERE id=$1",
            &[
                &id,
                &hash,
                &mail,
                &time.timestamp(),
                &contexts,
                &reviewed,
                &arrived,
            ],
        )?;
        tx.execute(
            "UPDATE pilot.slack_threads SET metadata=$2,posts=$3,latest_incoming=$4,
                    archive_only=false WHERE message_id=$1",
            &[&id, &metadata, &posts, &high_water],
        )?;
    } else {
        let thread = Uuid::new_v4();
        tx.execute(
            "INSERT INTO pilot.threads(id,contexts) VALUES($1,$2)",
            &[&thread, &contexts],
        )?;
        tx.execute(
            "INSERT INTO pilot.messages(id,fingerprint,headers,sent_at,thread_id,route,
                    contexts,reviewed_contexts) VALUES($1,$2,$3,$4,$5,'classified',$6,$7)",
            &[
                &id,
                &hash,
                &mail,
                &time.timestamp(),
                &thread,
                &contexts,
                &reviewed,
            ],
        )?;
        tx.execute(
            "INSERT INTO pilot.slack_threads(message_id,workspace_id,channel_id,
                    thread_ts,metadata,posts,latest_incoming) VALUES($1,$2,$3,$4,$5,$6,$7)",
            &[
                &id,
                &row.workspace_id,
                &row.channel_id,
                &row.thread_ts,
                &metadata,
                &posts,
                &high_water,
            ],
        )?;
    }
    Ok(json!(true))
}

// Re-evaluate only undecided memberships. Keep archived history, completed
// decisions, explicitly moved threads and task associations intact.
pub(in super::super) fn reroute(tx: &mut Transaction) -> Result<()> {
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    for item in tx.query(
        "SELECT m.id,m.thread_id,m.contexts,m.reviewed_contexts,sl.archive_only,
                ARRAY(SELECT s.context FROM pilot.slack_subscriptions s JOIN pilot.contexts c ON c.name=s.context
                      WHERE s.workspace_id=sl.workspace_id AND s.channel_id=sl.channel_id
                        AND NOT c.archived AND c.triage_enabled ORDER BY s.context) AS current
         FROM pilot.slack_threads sl JOIN pilot.messages m ON sl.message_id=m.id
         WHERE NOT sl.manual AND m.issue_id IS NULL AND sl.posts<>'[]'
           AND (sl.archive_only OR NOT m.contexts <@ m.reviewed_contexts)", &[])? {
        let mut next: Vec<String> = item.get("current");
        let before: Vec<String> = item.get("contexts");
        let reviewed: Vec<String> = item.get("reviewed_contexts");
        let archived = next.is_empty();
        next.extend(reviewed.iter().cloned());
        next.sort();
        next.dedup();
        if next.is_empty() {
            next = before.clone();
        }
        if archived == item.get::<_,bool>("archive_only") && next == before {
            continue;
        }
        let id: &str = item.get("id");
        tx.execute("UPDATE pilot.threads SET contexts=$2 WHERE id=$1",
                   &[&item.get::<_,Uuid>("thread_id"),&next])?;
        tx.execute("UPDATE pilot.messages SET contexts=$2, revision=revision+1,
                    headers=jsonb_set(headers,'{seen}',to_jsonb($2::text[] <@ reviewed_contexts))
                    WHERE id=$1", &[&id,&next])?;
        tx.execute("UPDATE pilot.slack_threads SET archive_only=$2 WHERE message_id=$1",
                   &[&id,&archived])?;
    }
    Ok(())
}

pub(in super::super) fn reviewed(tx: &mut Transaction, id: &str, action: &str) -> Result<()> {
    let manual = matches!(action, "wrong-context" | "add-context");
    tx.execute(
        "UPDATE pilot.slack_threads SET manual=manual OR $2,
         archive_only=archive_only AND NOT $2,
         posts=CASE WHEN $3 THEN '[]'::jsonb ELSE posts END WHERE message_id=$1",
        &[&id, &manual, &(action == "ignore")],
    )?;
    tx.execute("UPDATE pilot.messages SET headers=jsonb_set(headers,'{seen}',to_jsonb(contexts <@ reviewed_contexts))
                WHERE id=$1", &[&id])?;
    Ok(())
}

pub(in super::super) fn posts(client: &mut Client, id: &str, revision: i64) -> Result<Value> {
    Ok(client.query_opt(
        "SELECT sl.posts FROM pilot.slack_threads sl JOIN pilot.messages m ON m.id=sl.message_id
         WHERE m.id=$1 AND m.revision=$2 AND sl.posts<>'[]' AND m.disposition IS DISTINCT FROM 'ignore'
           AND EXISTS(SELECT 1 FROM pilot.contexts c WHERE c.name=ANY(m.contexts) AND NOT c.archived)",
        &[&id,&revision])?.context("Slack thread changed. Refresh first")?.get(0))
}
