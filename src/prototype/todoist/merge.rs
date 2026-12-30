//! Three-way merge for ordinary fields and the task hierarchy. Arrival
//! order never decides which of two manual edits to keep.
use super::{review::Reviews, *};
use std::collections::BTreeSet;

pub(super) const SHARED: [&str; 4] = ["title", "priority", "scheduled", "deadline"];

pub(super) fn values(t: &Task, raw: &Value) -> Result<Value> {
    let mut row = raw.clone();
    if let Some(content) = raw.get("content") {
        let content = content.as_str().context("Missing title")?;
        let title = content
            .strip_prefix(&format!("{} · ", t.key))
            .unwrap_or(content)
            .trim();
        ensure!(
            !title.is_empty()
                && title.chars().count() <= 350
                && !title.chars().any(char::is_control),
            "Review title in Todoist"
        );
        row["title"] = json!(title);
    }
    if let Some(p) = row.get("priority") {
        ensure!(matches!(p.as_i64(), Some(1..=4)), "Invalid priority");
    }
    if let Some(done) = row.get("completed") {
        ensure!(done.is_boolean(), "Missing completion");
    }
    if let Some(v) = row.get("deadline").filter(|v| !v.is_null()) {
        ensure!(
            tasks::date(v.as_str().context("Invalid deadline")?)?.is_some(),
            "Invalid deadline"
        );
    }
    if let Some(v) = row.get("scheduled").filter(|v| !v.is_null()) {
        let text = v.as_str().context("Invalid schedule")?;
        ensure!(
            text.len() <= 128
                && !text.chars().any(char::is_control)
                && tasks::date(text.get(..10).context("Invalid schedule")?)?.is_some(),
            "Invalid schedule"
        );
    }
    Ok(row)
}

fn protect(task: &mut Task, field: &str) {
    if !task.manual.iter().any(|f| f == field) {
        task.manual.push(field.into());
    }
}

fn fields(
    tx: &mut Transaction,
    reviews: &mut Reviews,
    t: &mut Task,
    link: &mut Link,
    remote: &Value,
    deadlines: bool,
) -> Result<()> {
    for field in SHARED {
        if field == "deadline" && !deadlines {
            continue;
        }
        let Some(other) = remote.get(field) else {
            continue;
        };
        let local = &t.data[field];
        let Some(base) = link.common.get(field) else {
            // A feature may have become available since initial binding.
            // There is no common ancestor if both sides have data.
            if local == other || other.is_null() {
                link.common[field] = other.clone();
                continue;
            }
            link.common[field] = Value::Null;
            continue;
        };
        if local == other {
            if base != other {
                protect(t, field);
            }
            link.common[field] = other.clone();
            reviews.close(tx, t.id, field)?;
        } else if other == base {
            reviews.close(tx, t.id, field)?;
        } else {
            if local != base && t.manual(field) {
                let decision = reviews.ask(
                    tx,
                    t.id,
                    field,
                    "conflict",
                    json!({"base":base,"remote":other,"local":local,"version":t.version(field)}),
                )?;
                if decision != "remote" {
                    continue;
                }
            }
            t.data[field] = other.clone();
            link.common[field] = other.clone();
            protect(t, field);
            reviews.close(tx, t.id, field)?;
        }
    }
    Ok(())
}

pub(super) fn remote_row(inv: &Inventory, links: &Links, t: &Task) -> Option<Value> {
    let row = safe(inv, links, &Key::Item(t.id))?;
    values(t, row).ok()
}

fn visible_child(
    id: Uuid,
    cat: &Catalog,
    previous: &Links,
    inv: &Inventory,
    links: &Links,
) -> bool {
    let child = &cat.tasks[&id];
    let Some(parent) = child.parent.and_then(|p| bound(previous, &Key::Item(p))) else {
        return false;
    };
    let Some(old) = previous.get(&Key::Item(id)) else {
        return false;
    };
    let Some(row) = safe(inv, links, &Key::Item(id)) else {
        return false;
    };
    // A create or move receipt alone does not establish that the phone
    // ever saw this child under this parent.
    old.common.get("parent_id").is_some_and(|p| p == parent)
        && row["parent_id"] == parent
        && row["completed"] == true
}

fn new_work(tx: &mut Transaction, t: &mut Task, l: &mut Link, reviews: &mut Reviews) -> Result<()> {
    if t.done() && t.new_work(&l.work) {
        let choice = reviews.ask(
            tx,
            t.id,
            "completed",
            "new_work",
            json!({"version":t.version("completed"),"work":t.work,"remote":true,"local":true}),
        )?;
        match choice.as_str() {
            "keep" => (),
            "reopen" => t.data["completed"] = json!(false),
            _ => return Ok(()),
        }
    }
    reviews.close(tx, t.id, "completed")?;
    l.work.clone_from(&t.work);
    Ok(())
}

fn apply(tx: &mut Transaction, original: &Task, task: &mut Task) -> Result<()> {
    if task.data == original.data && task.manual == original.manual {
        return Ok(());
    }
    let row=tx.query_one("UPDATE pilot.issues SET title=$2::jsonb->>'title',priority=($2->>'priority')::smallint,
        deadline=($2->>'deadline')::date,scheduled=$2->>'scheduled',completed=($2->>'completed')::boolean,
        manual_fields=$3 WHERE id=$1 AND revision=$4 AND merged_into IS NULL RETURNING revision,field_versions",
        &[&task.id,&task.data,&task.manual,&original.revision])?;
    task.revision = row.get(0);
    task.versions = row.get(1);
    Ok(())
}

pub(super) struct Merge {
    pub reviews: Reviews,
    pub paused: BTreeSet<Uuid>,
    pub updates: usize,
}

pub(super) fn reconcile(
    tx: &mut Transaction,
    cat: &mut Catalog,
    previous: &Links,
    links: &mut Links,
    inv: &Inventory,
) -> Result<Merge> {
    let before = cat.tasks.clone();
    let mut reviews = Reviews::load(tx)?;
    let mut paused = BTreeSet::new();
    let mut ids = cat.tasks.keys().copied().collect::<Vec<_>>();
    ids.sort_by_key(|id| cat.depth(*id));
    // First merge independent fields, including those on completed tasks.
    for &id in &ids {
        let key = Key::Item(id);
        if bound(links, &key).is_none() {
            continue;
        }
        let t = cat.tasks.get_mut(&id).unwrap();
        let Some(row) = remote_row(inv, links, t) else {
            let l = links.get_mut(&key).unwrap();
            let raw = l.remote.as_ref().and_then(|r| inv.items.get(r));
            if !(raw.is_some_and(|r| r["absent"] == true)
                && t.done()
                && l.common["completed"] == true)
            {
                l.problem = Some(
                    if raw.is_some_and(|r| r["recurring"] == true) {
                        "Recurring task · review in Todoist"
                    } else {
                        "Check missing, moved or unsupported task in Todoist"
                    }
                    .into(),
                );
            }
            paused.insert(id);
            continue;
        };
        let l = links.get_mut(&key).unwrap();
        fields(tx, &mut reviews, t, l, &row, inv.limits.deadlines)?;
    }

    // A remote completion applies only to work known to be in this branch.
    // Preserve completed siblings while holding the path to unseen work open.
    let mut open_path = BTreeSet::new();
    let mut closed = BTreeSet::new();
    for &id in &ids {
        if paused.contains(&id) || closed.contains(&id) {
            continue;
        }
        let key = Key::Item(id);
        let t = &cat.tasks[&id];
        let Some(row) = safe(inv, links, &key) else {
            continue;
        };
        let Some(remote) = row["completed"].as_bool() else {
            continue;
        };
        let common = links[&key].common["completed"].as_bool();
        if common.is_none() {
            continue;
        }
        if remote && !t.done() && common == Some(false) && !open_path.contains(&id) {
            let branch = cat.branch(id);
            let unseen: Vec<_> = branch
                .iter()
                .copied()
                .filter(|&c| {
                    c != id && !cat.tasks[&c].done() && !visible_child(c, cat, previous, inv, links)
                })
                .collect();
            if !unseen.is_empty() || reviews.has(id, "completed", "unseen") {
                let token = super::super::branch_token(
                    branch
                        .iter()
                        .map(|c| (cat.tasks[c].key.clone(), cat.tasks[c].revision)),
                );
                let affected: Vec<_> = branch
                    .iter()
                    .filter(|c| !cat.tasks[c].done())
                    .map(|c| &cat.tasks[c].key)
                    .collect();
                let observed: Vec<_> = branch
                    .iter()
                    .map(|c| {
                        let r = safe(inv, links, &Key::Item(*c));
                        json!([
                            c,
                            r.map(|r| &r["completed"]),
                            r.map(|r| &r["parent_id"]),
                            r.map(|r| &r["updated_at"])
                        ])
                    })
                    .collect();
                let choice = reviews.ask(
                    tx,
                    id,
                    "completed",
                    "unseen",
                    json!({
                        "version":t.version("completed"),"tree":token,"affected":affected,
                        "seen":observed,"local":false,"remote":true,"base":false
                    }),
                )?;
                match choice.as_str() {
                    "complete" => {
                        closed.extend(branch.iter().copied());
                        for child in branch {
                            cat.tasks.get_mut(&child).unwrap().data["completed"] = json!(true);
                        }
                    }
                    "open" => {
                        open_path.insert(id);
                        for child in unseen {
                            let mut n = Some(child);
                            while let Some(c) = n {
                                open_path.insert(c);
                                if c == id {
                                    break;
                                }
                                n = cat.tasks[&c].parent;
                            }
                        }
                    }
                    _ => {
                        paused.extend(branch);
                        continue;
                    }
                }
                reviews.close(tx, id, "completed")?;
            } else {
                cat.tasks.get_mut(&id).unwrap().data["completed"] = json!(true);
            }
        }
        let t = cat.tasks.get_mut(&id).unwrap();
        let l = links.get_mut(&key).unwrap();
        if open_path.contains(&id) {
            t.data["completed"] = json!(false);
            l.common["completed"] = json!(remote);
        } else if remote == t.done() {
            l.common["completed"] = json!(remote);
        } else if !remote && common == Some(true) {
            t.data["completed"] = json!(false);
            l.common["completed"] = json!(false);
        }
    }
    for &id in ids.iter().rev() {
        let key = Key::Item(id);
        if !paused.contains(&id)
            && let Some(l) = links.get_mut(&key)
            && l.remote.is_some()
            && l.common["completed"].is_boolean()
        {
            let t = cat.tasks.get_mut(&id).unwrap();
            if t.done() != before[&id].done() {
                // The deferred status write below advances this field once.
                t.versions["completed"] = json!(t.revision + 1);
            }
            new_work(tx, t, l, &mut reviews)?;
        }
        // Reopening never resurrects siblings. An unconfirmed completion
        // cannot close an ancestor above an open child.
        let t = &cat.tasks[&id];
        if !t.done()
            && let Some(parent) = t.parent
        {
            cat.tasks
                .get_mut(&parent)
                .context("Invalid task hierarchy")?
                .data["completed"] = json!(false);
        }
    }
    let mut updates = 0;
    for (id, t) in &mut cat.tasks {
        apply(tx, &before[id], t)?;
        if before[id].revision != t.revision {
            updates += 1;
        }
    }
    Ok(Merge {
        reviews,
        paused,
        updates,
    })
}
