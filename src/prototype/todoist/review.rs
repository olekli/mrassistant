//! Decisions are pinned to the evidence displayed to the reader. They are
//! rechecked on a fresh pull, including after a server restart.
use super::*;
use std::collections::{BTreeMap, BTreeSet};

struct Review {
    id: Uuid,
    kind: String,
    evidence: Value,
    choice: Option<String>,
}
#[derive(Default)]
pub(super) struct Reviews {
    active: BTreeMap<(Uuid, String), Review>,
    pub held: BTreeSet<(Uuid, String)>,
}
impl Reviews {
    pub fn load(tx: &mut Transaction) -> Result<Self> {
        let mut book = Self::default();
        for row in tx.query(
            "SELECT issue_id,field,id,kind,evidence,choice FROM pilot.todoist_reviews
            WHERE resolved_at IS NULL FOR UPDATE",
            &[],
        )? {
            book.active.insert(
                (row.get(0), row.get(1)),
                Review {
                    id: row.get(2),
                    kind: row.get(3),
                    evidence: row.get(4),
                    choice: row.get(5),
                },
            );
        }
        Ok(book)
    }

    pub fn has(&self, id: Uuid, field: &str, kind: &str) -> bool {
        self.active
            .get(&(id, field.into()))
            .is_some_and(|r| r.kind == kind)
    }

    pub fn close(&mut self, tx: &mut Transaction, id: Uuid, field: &str) -> Result<()> {
        if let Some(old) = self.active.remove(&(id, field.into())) {
            tx.execute(
                "UPDATE pilot.todoist_reviews SET resolved_at=now() WHERE id=$1",
                &[&old.id],
            )?;
        }
        Ok(())
    }

    pub fn ask(
        &mut self,
        tx: &mut Transaction,
        task: Uuid,
        field: &str,
        kind: &str,
        evidence: Value,
    ) -> Result<String> {
        let key = (task, field.to_owned());
        if let Some(r) = self.active.get(&key)
            && r.evidence == evidence
            && r.kind == kind
        {
            if let Some(choice) = &r.choice {
                return Ok(choice.clone());
            }
            self.held.insert(key);
            return Ok(String::new());
        }
        self.close(tx, task, field)?;
        let id = tx
            .query_one(
                "INSERT INTO pilot.todoist_reviews(issue_id,field,kind,evidence)
            VALUES($1,$2,$3,$4) RETURNING id",
                &[&task, &field, &kind, &evidence],
            )?
            .get(0);
        self.held.insert(key.clone());
        self.active.insert(
            key,
            Review {
                id,
                kind: kind.into(),
                evidence,
                choice: None,
            },
        );
        Ok(String::new())
    }
}

pub(in super::super) fn resolve(tx: &mut Transaction, id: Uuid, arg: &str) -> Result<()> {
    let (review, choice) = arg.split_once(' ').context("Use :resolve in the reader")?;
    let review: Uuid = review.parse()?;
    let row = tx
        .query_opt(
            "SELECT r.kind,r.evidence,r.field,coalesce((i.field_versions->>r.field)::bigint,0)
        FROM pilot.todoist_reviews r JOIN pilot.issues i ON i.id=r.issue_id
        JOIN pilot.contexts c ON c.name=i.context AND NOT c.archived
        JOIN pilot.todoist_links l ON l.kind='item' AND l.local_id=i.id::text
        CROSS JOIN pilot.todoist_account a
        WHERE a.enabled AND r.id=$1 AND r.issue_id=$2 AND r.resolved_at IS NULL AND r.choice IS NULL
          AND l.remote_id IS NOT NULL AND i.merged_into IS NULL
        FOR UPDATE OF r",
            &[&review, &id],
        )?
        .context("Sync review changed. Refresh and review again")?;
    let kind: &str = row.get(0);
    let evidence: Value = row.get(1);
    ensure!(
        matches!(
            (kind, choice),
            ("conflict", "remote" | "local")
                | ("unseen", "open" | "complete")
                | ("new_work", "keep" | "reopen")
        ),
        "Invalid resolution"
    );
    ensure!(
        evidence["version"] == row.get::<_, i64>(3),
        "Task changed. Review again"
    );
    if kind == "unseen" {
        let (_, digest) = tasks::hierarchy::branch(tx, id)?;
        ensure!(
            evidence["tree"] == digest,
            "Task tree changed. Review again"
        );
    }
    tx.execute(
        "UPDATE pilot.todoist_reviews SET choice=$2,decided_at=now() WHERE id=$1",
        &[&review, &choice],
    )?;
    tx.execute(
        "UPDATE pilot.todoist_account SET next_poll=least(next_poll,now()+interval '30 seconds')",
        &[],
    )?;
    Ok(())
}
