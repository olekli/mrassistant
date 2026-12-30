//! All writers acquire the branch lock before issue row locks. A leaf
//! completion never implies consent to close newly added descendants.
use super::{Context, Result, Transaction, Uuid, ensure};

pub(in super::super) fn lock(tx: &mut Transaction) -> Result<()> {
    tx.query_one("SELECT pg_advisory_xact_lock(18720004)", &[])?;
    Ok(())
}

pub(super) fn check_parent(tx: &mut Transaction, parent: Uuid, open: bool) -> Result<()> {
    if open {
        tx.query_opt("SELECT FROM pilot.issues WHERE id=$1 AND NOT completed AND merged_into IS NULL FOR UPDATE", &[&parent])?
            .context("Reopen the parent before adding an open subtask")?;
    }
    Ok(())
}

pub(in super::super) fn reopen(tx: &mut Transaction, id: Uuid) -> Result<()> {
    tx.execute(
        "WITH RECURSIVE path AS (
            SELECT id,parent_id FROM pilot.issues WHERE id=$1 AND merged_into IS NULL
            UNION SELECT p.id,p.parent_id FROM pilot.issues p JOIN path c ON c.parent_id=p.id
         ) UPDATE pilot.issues SET completed=false
           WHERE completed AND id IN (SELECT id FROM path)",
        &[&id],
    )?;
    Ok(())
}

pub(in super::super) fn branch(tx: &mut Transaction, id: Uuid) -> Result<(Vec<Uuid>, String)> {
    let rows = tx.query(
        "WITH RECURSIVE tree AS (
            SELECT id FROM pilot.issues WHERE id=$1 AND merged_into IS NULL
            UNION SELECT c.id FROM pilot.issues c JOIN tree t ON t.id=c.parent_id
         ) SELECT i.id,i.number,i.revision,i.completed FROM pilot.issues i JOIN tree t USING(id)
           ORDER BY i.number FOR UPDATE OF i",
        &[&id],
    )?;
    let token = super::super::branch_token(
        rows.iter()
            .map(|r| (format!("PILOT-{}", r.get::<_, i64>(1)), r.get(2))),
    );
    let open = rows
        .into_iter()
        .filter(|r| !r.get::<_, bool>(3))
        .map(|r| r.get(0))
        .collect();
    Ok((open, token))
}

pub(in super::super) fn complete(
    tx: &mut Transaction,
    id: Uuid,
    approval: Option<&str>,
) -> Result<()> {
    let (open, token) = branch(tx, id)?;
    let count = open.iter().filter(|child| **child != id).count();
    match approval {
        Some(guard) => ensure!(
            guard == token,
            "Task tree changed. Review the subtasks again"
        ),
        None => ensure!(
            count == 0,
            "Cannot complete task. {count} open subtasks remain. Review them in Task or Briefing"
        ),
    }
    if !open.is_empty() {
        tx.execute(
            "UPDATE pilot.issues SET completed=true WHERE id=ANY($1) AND NOT completed",
            &[&open],
        )?;
    }
    Ok(())
}
