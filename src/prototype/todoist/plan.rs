//! Build at most one batch from the current desired state. The database
//! itself is the durable queue for unsent changes. Children wait for a
//! verified parent ID, including across restart and partial responses.
use super::{
    journal::{Journal, Write},
    merge::{Merge, SHARED},
    *,
};
use std::collections::{BTreeMap as Map, BTreeSet as Set};

struct Batch<'a> {
    cat: &'a Catalog,
    links: &'a Links,
    inv: &'a Inventory,
    merge: &'a Merge,
    journal: &'a mut Journal,
    descriptions: bool,
    writes: Vec<Write>,
    overflow: Set<Uuid>,
    covering: Set<Uuid>,
    by_remote: Map<String, Uuid>,
}
fn problem(l: &mut Link, why: &str) {
    l.pending = true;
    l.problem.get_or_insert_with(|| why.into());
}

fn description(old: &str, t: &Task, deadline: bool) -> Option<String> {
    // Touch only our own single line. An ambiguous marker or an overly
    // long user description is left untouched.
    let marker = format!("[mrassistant] {}", t.key);
    let managed = if deadline {
        marker.clone()
    } else {
        let date = t.data["deadline"].as_str().unwrap_or("—");
        format!("{marker} · Deadline {date}")
    };
    let mut found = 0;
    let mut new = String::new();
    for line in old.split_inclusive('\n') {
        let original = line.trim_end_matches(['\r', '\n']);
        if original == marker || original.starts_with(&format!("{marker} · Deadline ")) {
            found += 1;
            new.push_str(&managed);
            new.push_str(&line[original.len()..]);
        } else {
            new.push_str(line);
        }
    }
    if found == 0 {
        if old.contains("[mrassistant]") {
            return None;
        }
        if !new.is_empty() && !new.ends_with('\n') {
            new.push('\n');
        }
        new.push_str(&managed);
    }
    (found <= 1 && old != new && new.len() <= 16000).then_some(new)
}

fn project_key(ctx: &str) -> Key {
    Key::Project(ctx.into())
}

impl Batch<'_> {
    fn offer(&mut self, l: &mut Link, w: Write) -> bool {
        l.pending = true;
        if self.writes.len() >= 100 {
            return false;
        }
        if let Some(write) = self.journal.choose(w) {
            self.writes.push(write);
            return true;
        }
        false
    }

    fn projects(&mut self, links: &mut Links) {
        let mut capacity = self.inv.free_projects();
        for context in self.cat.contexts.keys() {
            let key = project_key(context);
            let l = links.get_mut(&key).unwrap();
            if let Some(id) = &l.remote {
                let Some(row) = safe(self.inv, self.links, &key) else {
                    problem(l, "Project missing, shared, archived or moved");
                    continue;
                };
                if row["name"] != *context {
                    self.offer(
                        l,
                        Write::new(
                            key,
                            "project_update",
                            json!({"id":id,"name":context}),
                            json!({"name":context}),
                            row,
                        ),
                    );
                }
            } else {
                let retry = self.journal.creating(&key);
                if !retry
                    && self
                        .inv
                        .projects
                        .values()
                        .any(|p| p["name_hash"] == hash(context.as_bytes()))
                {
                    problem(l, "Personal project already exists · review binding");
                    continue;
                }
                if capacity == 0 && !retry {
                    problem(l, "No free personal project slots");
                    continue;
                }
                let args = json!({"name":context});
                self.offer(
                    l,
                    Write::new(key, "project_add", args.clone(), args, &Value::Null),
                );
                capacity = capacity.saturating_sub(1);
            }
        }
    }

    fn sections(&mut self, links: &mut Links) {
        let mut count = Map::<&str, usize>::new();
        for section in self.inv.sections.values().filter(|s| s["archived"] != true) {
            if let Some(project) = section["project_id"].as_str() {
                *count.entry(project).or_default() += 1;
            }
        }
        let mut sections: Vec<_> = self.cat.sections.iter().collect();
        sections.sort_by_key(|(id, pair)| (*pair, *id));
        for (&id, (context, name)) in sections {
            let key = Key::Section(id);
            let l = links.get_mut(&key).unwrap();
            let Some(project) =
                bound(self.links, &project_key(context)).filter(|p| self.inv.private(p))
            else {
                l.pending = true;
                continue;
            };
            if let Some(remote) = &l.remote {
                let Some(row) = safe(self.inv, self.links, &key) else {
                    problem(l, "Section missing, archived or moved");
                    continue;
                };
                if row["name"] != *name {
                    self.offer(
                        l,
                        Write::new(
                            key,
                            "section_update",
                            json!({"id":remote,"name":name}),
                            json!({"name":name}),
                            row,
                        ),
                    );
                }
            } else {
                let used = count.entry(project).or_default();
                if *used >= self.inv.limits.sections.min(20) && !self.journal.creating(&key) {
                    problem(l, "Section limit · tasks appear outside sections");
                    self.overflow.insert(id);
                    continue;
                }
                *used += 1;
                self.offer(
                    l,
                    Write::new(
                        key,
                        "section_add",
                        json!({"project_id":project,"name":name}),
                        json!({"name":name}),
                        &Value::Null,
                    ),
                );
            }
        }
    }

    // Only roots have section placement. A section move would detach a subtask.
    fn placement(&self, t: &Task) -> Result<(&'static str, &str)> {
        if let Some(id) = t.parent {
            let key = Key::Item(id);
            let row = safe(self.inv, self.links, &key).context("Parent pending")?;
            ensure!(
                row["completed"] == false && !self.merge.paused.contains(&id),
                "Parent completion pending"
            );
            return Ok(("parent_id", bound(self.links, &key).unwrap()));
        }
        if let Some(section) = t.section.filter(|s| !self.overflow.contains(s)) {
            let key = Key::Section(section);
            safe(self.inv, self.links, &key).context("Section pending")?;
            return Ok(("section_id", bound(self.links, &key).unwrap()));
        }
        Ok((
            "project_id",
            bound(self.links, &project_key(&t.context)).context("Project pending")?,
        ))
    }

    fn attributes(&self, t: &Task, observed: Option<&Value>) -> (Value, Value) {
        let mut args = json!({});
        let mut expected = json!({});
        for field in SHARED {
            if field == "deadline" && !self.inv.limits.deadlines {
                continue;
            }
            if let Some(row) = observed
                && (row.get(field).is_none()
                    || row[field] == t.data[field]
                    || self.merge.reviews.held.contains(&(t.id, field.into()))
                    || self.links[&Key::Item(t.id)].common.get(field).is_none())
            {
                continue;
            }
            expected[field] = t.data[field].clone();
            if observed.is_none() && t.data[field].is_null() {
                continue;
            }
            match field {
                "title" => {
                    args["content"] =
                        json!(format!("{} · {}", t.key, t.data[field].as_str().unwrap()))
                }
                "priority" => args["priority"] = json!(5 - t.data[field].as_i64().unwrap()),
                "scheduled" => args["due"] = t.data[field].clone(),
                _ => args[field] = t.data[field].clone(),
            }
        }
        if self.descriptions
            && let Some(old) = observed.map_or(Some(""), |r| r["description"].as_str())
            && let Some(new) = description(old, t, self.inv.limits.deadlines)
        {
            expected["description"] = json!(new);
            args["description"] = json!(new);
        }
        (args, expected)
    }

    fn cascade(&self, t: &Task, id: &str, closing: bool) -> Option<Set<Uuid>> {
        let mut affected = Set::new();
        let local = self.cat.branch(t.id);
        let mut branch = Set::from([id]);
        loop {
            let n = branch.len();
            for (child, row) in &self.inv.items {
                if !row["parent_id"]
                    .as_str()
                    .is_some_and(|p| branch.contains(p))
                {
                    continue;
                }
                branch.insert(child);
                if closing && row["completed"] == true {
                    continue;
                }
                let c = self.by_remote.get(child)?;
                if !local.contains(c)
                    || self.merge.paused.contains(c)
                    || (closing && !self.cat.tasks[c].done())
                {
                    return None;
                }
                affected.insert(*c);
            }
            if branch.len() == n {
                return Some(affected);
            }
        }
    }

    fn can_reopen(&self, t: &Task, row: &Value) -> bool {
        let mut current = t;
        let mut remote = row;
        for _ in 0..=self.cat.tasks.len() {
            let Some(parent) = remote["parent_id"].as_str() else {
                let Some(section) = remote["section_id"].as_str() else {
                    return true;
                };
                return self
                    .inv
                    .sections
                    .get(section)
                    .is_some_and(|s| s["archived"] == false);
            };
            let Some(id) = self.by_remote.get(parent) else {
                return false;
            };
            if current.parent != Some(*id) || self.merge.paused.contains(id) {
                return false;
            }
            current = &self.cat.tasks[id];
            if current.done() {
                return false;
            }
            remote = &self.inv.items[parent];
        }
        false
    }

    fn existing(&mut self, t: &Task, l: &mut Link, remote: &str, row: &Value) {
        let key = Key::Item(t.id);
        let (mut args, expected) = self.attributes(t, Some(row));
        if !args.as_object().unwrap().is_empty() {
            args["id"] = json!(remote);
            self.offer(
                l,
                Write::new(key.clone(), "item_update", args, expected, row),
            );
        }
        if self.merge.paused.contains(&t.id) {
            l.pending = true;
            return;
        }
        let Some(done) = row["completed"].as_bool() else {
            problem(l, "Missing completion state");
            return;
        };
        let same_parent = match t.parent {
            Some(parent) => {
                bound(self.links, &Key::Item(parent)).is_some_and(|r| row["parent_id"] == r)
            }
            None => row.get("parent_id").is_some_and(Value::is_null),
        };
        let placement = self.placement(t).map(|(f, v)| (f, v.to_owned()));
        if !same_parent || t.parent.is_none() {
            if let Ok((field, destination)) = placement {
                let expected = match field {
                    "section_id" => json!({"parent_id":null,"section_id":destination}),
                    "parent_id" => json!({"parent_id":destination}),
                    _ => json!({"section_id":null,"parent_id":null}),
                };
                if !expected
                    .as_object()
                    .unwrap()
                    .iter()
                    .all(|(k, v)| row.get(k) == Some(v))
                {
                    if self.cascade(t, remote, false).is_some() {
                        self.offer(
                            l,
                            Write::new(
                                key,
                                "item_move",
                                json!({"id":remote,(field):destination}),
                                expected,
                                row,
                            ),
                        );
                    } else {
                        problem(l, "Move blocked · check other Todoist subtasks");
                    }
                    return;
                }
            } else {
                l.pending = true;
                if !same_parent {
                    return;
                }
            }
        }
        if same_parent {
            l.common["parent_id"] = row["parent_id"].clone();
            l.common["section_id"] = row["section_id"].clone();
        }
        if done == t.done() {
            return;
        }
        if self.covering.contains(&t.id) {
            l.pending = true;
            return;
        }
        if t.done() {
            let Some(affected) = self.cascade(t, remote, true) else {
                problem(l, "Completion blocked · check other Todoist subtasks");
                return;
            };
            if self.offer(
                l,
                Write::new(
                    key,
                    "item_complete",
                    json!({"id":remote}),
                    json!({"completed":true, "_cascade":affected}),
                    row,
                ),
            ) {
                self.covering.extend(affected);
            }
        } else if self.can_reopen(t, row) {
            self.offer(
                l,
                Write::new(
                    key,
                    "item_uncomplete",
                    json!({"id":remote}),
                    json!({"completed":false}),
                    row,
                ),
            );
        } else {
            problem(l, "Reopening blocked · check parent or section in Todoist");
        }
    }

    fn items(&mut self, links: &mut Links) {
        let mut count = Map::<String, usize>::new();
        for row in self.inv.items.values().filter(|r| r["completed"] != true) {
            if let Some(project) = row["project_id"].as_str() {
                *count.entry(project.into()).or_default() += 1;
            }
        }
        let mut ids: Vec<_> = self.cat.tasks.keys().copied().collect();
        ids.sort_by_key(|id| (self.cat.depth(*id), *id));
        for id in ids {
            let t = &self.cat.tasks[&id];
            let key = Key::Item(id);
            let Some(l) = links.get_mut(&key) else {
                continue;
            };
            l.checked = Some(t.revision);
            let Some(project) =
                bound(self.links, &project_key(&t.context)).filter(|p| self.inv.private(p))
            else {
                l.pending = true;
                continue;
            };
            // Imported subjects from earlier versions may not fit the
            // adapter's one-line contract. Keep the rest of the batch usable.
            if !t.valid_title() && (!t.done() || l.remote.is_some()) && !self.journal.creating(&key)
            {
                problem(l, "Edit the task title · use one line of 1–350 characters");
                continue;
            }
            if let Some(remote) = l.remote.clone() {
                if let Some(row) = merge::remote_row(self.inv, self.links, t) {
                    self.existing(t, l, &remote, &row);
                }
                continue;
            }
            let retry = self.journal.creating(&key);
            if t.provisional || (t.done() && !retry) {
                continue;
            }
            if self.merge.paused.contains(&id) {
                l.pending = true;
                continue;
            }
            let used = count.entry(project.to_owned()).or_default();
            if *used >= self.inv.limits.tasks && !retry {
                problem(l, "Task limit reached in Todoist");
                continue;
            }
            let Ok((field, destination)) = self.placement(t) else {
                l.pending = true;
                continue;
            };
            let (mut args, mut expected) = self.attributes(t, None);
            args["project_id"] = json!(project);
            args[field] = json!(destination);
            expected["parent_id"] = args["parent_id"].clone();
            if t.parent.is_none() {
                expected["section_id"] = args["section_id"].clone();
            }
            expected["completed"] = json!(false);
            expected["_work"] = json!(t.work);
            *used += 1;
            self.offer(l, Write::new(key, "item_add", args, expected, &Value::Null));
        }
    }
}

pub(super) fn plan(
    cat: &Catalog,
    inv: &Inventory,
    links: &mut Links,
    merge: &Merge,
    journal: &mut Journal,
    descriptions: bool,
) -> Vec<Write> {
    let snapshot = links.clone();
    let mut batch = Batch {
        cat,
        links: &snapshot,
        inv,
        merge,
        journal,
        descriptions,
        writes: vec![],
        overflow: Set::new(),
        covering: Set::new(),
        by_remote: cat
            .tasks
            .keys()
            .filter_map(|id| bound(&snapshot, &Key::Item(*id)).map(|r| (r.to_owned(), *id)))
            .collect(),
    };
    batch.projects(links);
    batch.sections(links);
    batch.items(links);
    batch.writes
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn managed_lines_preserve_user_text() {
        let t = Task {
            id: Uuid::nil(),
            context: "home".into(),
            key: "PILOT-1".into(),
            parent: None,
            section: None,
            revision: 1,
            versions: json!({}),
            data: json!({"deadline":"2027-01-20"}),
            manual: vec![],
            instructed: vec![],
            work: vec![],
            provisional: false,
        };
        assert_eq!(
            description("Keep\n[ mrassistant ]\n", &t, true).unwrap(),
            "Keep\n[ mrassistant ]\n[mrassistant] PILOT-1"
        );
        assert_eq!(
            description("Keep\n[mrassistant] PILOT-1\nMore", &t, false).unwrap(),
            "Keep\n[mrassistant] PILOT-1 · Deadline 2027-01-20\nMore"
        );
        assert_eq!(description("[mrassistant] PILOT-1", &t, true), None);
        assert!(description("[mrassistant] user text", &t, false).is_none());
    }
}
