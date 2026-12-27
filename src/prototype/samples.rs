//! Optional, fixed example correspondence. Ingestion alone never applies reviews.
use super::mail::install_message;
use crate::contexts::Layout;
use anyhow::{Result, ensure};
use serde::Deserialize;

#[derive(Deserialize)]
struct Conversation {
    slug: String,
    subject: String,
    messages: Vec<Letter>,
    #[cfg(feature = "prototype-server")]
    todo: Option<SampleTodo>,
}

#[derive(Deserialize)]
struct Letter {
    from: String,
    cc: Option<String>,
    date: String,
    body: String,
    #[serde(default)]
    seen: bool,
    #[cfg(feature = "prototype-server")]
    review: Option<String>,
}

#[cfg(feature = "prototype-server")]
#[derive(Deserialize)]
pub(super) struct SampleTodo {
    pub title: String,
    pub priority: i16,
    pub deadline: Option<String>,
    pub scheduled: Option<String>,
    pub completed: bool,
    note: Option<String>,
}

fn conversations() -> Result<Vec<Conversation>> {
    Ok(serde_json::from_str(include_str!(
        "../../examples/prototype/sample_mail.json"
    ))?)
}

impl Conversation {
    fn id(&self, n: usize) -> String {
        format!("sample-{}-{}@pilot.example", self.slug, n + 1)
    }
}

pub(super) fn install(layout: &Layout) -> Result<Vec<String>> {
    let mut ids = Vec::new();
    for thread in conversations()? {
        crate::contexts::validate_id(&thread.slug)?;
        let mut references = Vec::new();
        for (n, letter) in thread.messages.iter().enumerate() {
            let id = thread.id(n);
            let date = chrono::DateTime::parse_from_rfc3339(&letter.date)?.to_rfc2822();
            let reply = if n == 0 { "" } else { "Re: " };
            let mut raw = format!(
                "From: {}\nTo: Pilot <pilot@example.test>\nSubject: {reply}{}\nDate: {date}\nMessage-ID: <{id}>\n",
                letter.from, thread.subject
            );
            if let Some(cc) = &letter.cc {
                raw.push_str(&format!("Cc: {cc}\n"));
            }
            if let Some(parent) = references.last() {
                raw.push_str(&format!(
                    "In-Reply-To: {parent}\nReferences: {}\n",
                    references.join(" ")
                ));
            }
            references.push(format!("<{id}>"));
            raw.push_str("MIME-Version: 1.0\nContent-Type: text/plain; charset=utf-8\nContent-Transfer-Encoding: 8bit\n\n");
            raw.push_str(&letter.body);
            raw.push('\n');
            let name = if letter.seen {
                format!("cur/{id}:2,S")
            } else {
                format!("new/{id}")
            };
            install_message(layout, &name, raw.as_bytes())?;
            ids.push(id);
        }
    }
    ensure!(!ids.is_empty(), "Empty sample data");
    Ok(ids)
}

// Only this explicit import can restore the built-in historical decisions.
// The socket request accepts no arbitrary message IDs, dispositions or tasks.
#[cfg(feature = "prototype-server")]
pub(super) fn history(client: &mut postgres::Client) -> Result<serde_json::Value> {
    use super::{Review, db};
    use serde_json::json;
    use uuid::Uuid;
    let threads = conversations()?;
    let mut tx = client.transaction()?;
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    let ignored: std::collections::HashSet<String> = tx
        .query("SELECT address FROM pilot.ignored_senders", &[])?
        .into_iter()
        .map(|r| r.get(0))
        .collect();
    let mut restored = 0;
    for thread in &threads {
        if thread.messages.iter().any(|letter| {
            super::mail::mailbox(&letter.from).is_some_and(|address| ignored.contains(&address))
        }) {
            continue;
        }
        let ids: Vec<_> = (0..thread.messages.len()).map(|n| thread.id(n)).collect();
        let rows = tx.query(
            "SELECT m.thread_id, m.revision<>1 OR m.issue_id IS NOT NULL OR t.issue_id IS NOT NULL
             FROM pilot.messages m JOIN pilot.threads t ON t.id=m.thread_id
             WHERE m.id=ANY($1) FOR UPDATE OF t,m",
            &[&ids],
        )?;
        ensure!(
            !rows.is_empty() && rows.len() == ids.len(),
            "Missing sample messages"
        );
        let group: Uuid = rows[0].get(0);
        ensure!(
            rows.iter().all(|r| r.get::<_, Uuid>(0) == group),
            "Split sample thread"
        );
        // Preserve the entire conversation once anyone has acted on it.
        if rows.iter().any(|row| row.get::<_, bool>(1))
            || tx
                .query_opt(
                    "SELECT 1 FROM pilot.messages WHERE thread_id=$1 AND revision>1 LIMIT 1",
                    &[&group],
                )?
                .is_some()
        {
            continue;
        }
        // Map only untouched built-in history, leaving manual decisions alone.
        if let Some(context) = tx
            .query_one("SELECT pilot.sample_context($1)", &[&ids[0]])?
            .get::<_, Option<String>>(0)
        {
            tx.execute(
                "UPDATE pilot.threads SET contexts=ARRAY[$1::text] WHERE id=$2",
                &[&context, &group],
            )?;
            tx.execute(
                "UPDATE pilot.messages SET contexts=ARRAY[$1::text] WHERE id=ANY($2)",
                &[&context, &ids],
            )?;
        }
        for (n, letter) in thread.messages.iter().enumerate() {
            let Some(action) = &letter.review else {
                continue;
            };
            let todo = if n == 0 { thread.todo.as_ref() } else { None };
            ensure!(
                (action == "acknowledge") == todo.is_none(),
                "Invalid sample review"
            );
            let mut line = action.clone();
            if let Some(note) = todo.and_then(|t| t.note.as_ref()) {
                line.push(' ');
                line.push_str(note);
            }
            let review = Review {
                message_id: ids[n].clone(),
                revision: 1,
                request_id: Uuid::new_v4(),
                line,
                context: None,
            };
            db::apply_review(&mut tx, &review, todo)?;
            restored += 1;
        }
    }
    tx.commit()?;
    Ok(json!({
        "threads": threads.len(),
        "messages": threads.iter().map(|t|t.messages.len()).sum::<usize>(),
        "reviews_restored": restored
    }))
}
