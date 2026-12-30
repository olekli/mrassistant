//! Submitted requests survive timeouts and process restarts. A provider
//! acknowledgement binds an ID. Only a later pull verifies its values.
use super::*;
use std::collections::{BTreeMap, BTreeSet};

#[derive(Debug)]
pub(super) struct Write {
    pub key: Key,
    pub command: Value,
    pub expected: Value,
    pub prior: Value,
}
impl Write {
    pub fn new(key: Key, kind: &str, args: Value, expected: Value, observed: &Value) -> Self {
        let id = Uuid::new_v4();
        let mut command = json!({"type":kind,"uuid":id,"args":args});
        if kind.ends_with("_add") {
            command["temp_id"] = json!(id);
        }
        let mut prior = json!({});
        for field in expected
            .as_object()
            .unwrap()
            .keys()
            .filter(|k| !k.starts_with('_'))
        {
            prior[field] = observed[field].clone();
        }
        Self {
            key,
            command,
            expected,
            prior,
        }
    }
    fn id(&self) -> Result<Uuid> {
        Ok(self.command["uuid"]
            .as_str()
            .context("Missing operation ID")?
            .parse()?)
    }
    fn kind(&self) -> &str {
        self.command["type"].as_str().unwrap_or_default()
    }
    fn create(&self) -> bool {
        self.kind().ends_with("_add")
    }
    fn matches(&self, row: &Value) -> bool {
        self.expected.as_object().is_some_and(|fields| {
            fields
                .iter()
                .all(|(k, v)| k.starts_with('_') || row.get(k) == Some(v))
        })
    }
}

#[derive(Default)]
pub(super) struct Journal {
    pub retries: BTreeMap<(Key, String), Write>,
    pub blocked: BTreeSet<(Key, String)>,
    pub rewind: bool,
    pub rebaseline: bool,
}

fn family(kind: &str) -> String {
    match kind {
        "item_complete" | "item_uncomplete" => "completion",
        k => k,
    }
    .into()
}

fn advance(tx: &mut Transaction, id: Uuid, state: &str, problem: Option<&str>) -> Result<()> {
    tx.execute(
        "UPDATE pilot.todoist_writes SET state=$2,problem=$3 WHERE id=$1",
        &[&id, &state, &problem],
    )?;
    Ok(())
}

pub(super) fn observe(
    tx: &mut Transaction,
    cat: &Catalog,
    links: &mut Links,
    inv: &Inventory,
    delta: &Value,
) -> Result<Journal> {
    let mut journal = Journal::default();
    let sql = "SELECT id,kind,local_id,command,expected,prior,state,problem,
        first_attempt<=now()-interval '13 days' OR first_attempt>now(),
        last_attempt<=now()-interval '15 minutes'
        FROM pilot.todoist_writes WHERE state IN ('sent','accepted','held') ORDER BY first_attempt,id FOR UPDATE";
    for row in tx.query(sql, &[])? {
        let id: Uuid = row.get(0);
        let key = Key::from(row.get(1), row.get(2))?;
        let write = Write {
            key: key.clone(),
            command: row.get(3),
            expected: row.get(4),
            prior: row.get(5),
        };
        let status: &str = row.get(6);
        let slot = (key.clone(), family(write.kind()));
        let raw = safe(inv, links, &key);
        let observed = match (&key, raw) {
            (Key::Item(i), Some(raw)) => cat.tasks.get(i).and_then(|t| merge::values(t, raw).ok()),
            _ => raw.cloned(),
        };
        let l = links.get_mut(&key).context("Lost task binding")?;
        if let Some(value) = observed.as_ref() {
            let rid = l.remote.as_deref().context("Missing receipt")?;
            let resource = format!("{}s", key.kind());
            let fresh = delta[&resource].get(rid);
            let accepted_create = write.create()
                && status == "accepted"
                && (!matches!(key, Key::Item(_))
                    || (value["title"].is_string() && value["completed"].is_boolean()));
            if accepted_create || (!write.create() && write.matches(value)) {
                // Establish the sent baseline even if a phone already
                // changed a field between creation and this first pull.
                for (field, v) in write
                    .expected
                    .as_object()
                    .context("Invalid expected values")?
                {
                    if field == "_work" {
                        l.work = serde_json::from_value(v.clone())?;
                    } else if !field.starts_with('_')
                        && (!matches!(field.as_str(), "section_id" | "parent_id")
                            || value.get(field) == Some(v))
                    {
                        l.common[field] = v.clone();
                    }
                }
                // Completing a parent is a single write that also updates
                // its descendants. Count only the original, observed subtree
                // as our change, preserving a later local reopen on any node.
                if let Some(ids) = write.expected.get("_cascade") {
                    for child in serde_json::from_value::<Vec<Uuid>>(ids.clone())? {
                        let key = Key::Item(child);
                        if safe(inv, links, &key).is_some_and(|r| r["completed"] == true) {
                            links.get_mut(&key).unwrap().common["completed"] = json!(true);
                        }
                    }
                }
                advance(tx, id, "confirmed", None)?;
                continue;
            }
            if !write.create() && fresh.is_some() {
                // Protect a newer local edit from our old receipt. Any
                // simultaneous change on another field still goes to merge.
                let mut changed = false;
                for (k, v) in write.prior.as_object().unwrap() {
                    if let Some(actual) = value.get(k) {
                        if actual == &write.expected[k] {
                            l.common[k] = actual.clone();
                        }
                        if actual != v {
                            changed = true;
                        }
                    }
                }
                if changed {
                    advance(tx, id, "superseded", None)?;
                    continue;
                }
            }
        }
        if status == "sent" && !row.get::<_, bool>(8) {
            // Do not advance past the event for a create with no ID yet.
            // We cannot identify that event until replay returns a binding.
            journal.rewind |= write.create();
            journal.retries.insert(slot, write);
            continue;
        }
        if status == "accepted"
            && write.create()
            && row.get::<_, Option<&str>>(7).is_none()
            && delta["full"] == false
        {
            // A full read during a lost receipt cannot carry values for
            // an unbound task. Once its ID is recovered, recheck once.
            advance(tx, id, "accepted", Some("Waiting for baseline"))?;
            journal.rebaseline = true;
        }
        l.pending = true;
        journal.blocked.insert(slot);
        if status == "held" {
            l.problem = row.get(7);
        } else if status == "sent" || row.get::<_, bool>(9) {
            let reason = if status == "sent" {
                "Replay expired · reconcile receipt"
            } else {
                "Write unverified · reconcile receipt"
            };
            advance(tx, id, "held", Some(reason))?;
            l.problem = Some(reason.into());
        }
    }
    Ok(journal)
}

impl Journal {
    pub fn creating(&self, key: &Key) -> bool {
        self.retries
            .keys()
            .any(|(k, op)| k == key && op.ends_with("_add"))
    }

    pub fn choose(&mut self, write: Write) -> Option<Write> {
        let slot = (write.key.clone(), family(write.kind()));
        if self.blocked.contains(&slot) {
            return None;
        }
        if self.retries.get(&slot).is_some_and(|old| {
            old.create()
                || (old.kind() == write.kind() && old.command["args"] == write.command["args"])
        }) {
            return self.retries.remove(&slot);
        }
        Some(write)
    }

    pub fn record(self, tx: &mut Transaction, batch: &[Write]) -> Result<()> {
        // With a full batch an unchanged retry may simply be waiting
        // for its slot. Only retire retries on a complete pass.
        for (_, old) in self.retries {
            // A rechecked local operation changed, was resolved by an
            // inbound delta, or is no longer safe to dispatch. Never
            // abandon the identity of an uncertain creation.
            if !old.create()
                && (batch.len() < 100
                    || batch
                        .iter()
                        .any(|w| w.key == old.key && family(w.kind()) == family(old.kind())))
            {
                advance(tx, old.id()?, "superseded", None)?;
            }
        }
        for w in batch {
            ensure!(tx.execute("INSERT INTO pilot.todoist_writes AS old
                (id,kind,local_id,command,expected,prior,state) VALUES($1,$2,$3,$4,$5,$6,'sent')
                ON CONFLICT(id) DO UPDATE SET last_attempt=clock_timestamp(),attempts=old.attempts+1
                WHERE old.state='sent' AND old.command=excluded.command AND old.kind=excluded.kind
                    AND old.local_id=excluded.local_id AND old.first_attempt>now()-interval '13 days'",
                &[&w.id()?,&w.key.kind(),&w.key.local(),&w.command,&w.expected,&w.prior])?==1,"Unsafe replay");
        }
        Ok(())
    }
}

pub(super) fn receipts(db: &mut Client, batch: &[Write], reply: &Value) -> Result<Value> {
    let mut tx = db.transaction()?;
    let mut applied = 0;
    let mut delay = 0;
    let mut unconfirmed = 0;
    for w in batch {
        let id = w.id()?;
        let s = &reply["sync_status"][id.to_string()];
        if s == "ok" {
            if w.create() {
                let Some(remote) = reply["temp_id_mapping"][id.to_string()]
                    .as_str()
                    .filter(|id| !id.is_empty())
                else {
                    unconfirmed += 1;
                    continue;
                };
                if tx.execute("UPDATE pilot.todoist_links SET remote_id=$3 WHERE kind=$1 AND local_id=$2
                     AND remote_id IS NULL AND NOT EXISTS(SELECT FROM pilot.todoist_links WHERE kind=$1 AND remote_id=$3)",
                    &[&w.key.kind(),&w.key.local(),&remote])?!=1{
                    advance(&mut tx,id,"held",Some("Conflicting provider ID"))?;
                    continue;
                }
                tx.execute(
                    "UPDATE pilot.todoist_writes SET received_id=$2 WHERE id=$1",
                    &[&id, &remote],
                )?;
            }
            advance(&mut tx, id, "accepted", None)?;
            applied += 1;
        } else {
            match s["http_code"].as_i64() {
                Some(429) => {
                    delay = delay.max(s["retry_after"].as_i64().unwrap_or(900).max(1));
                }
                Some(400..=499) => {
                    let reason = format!("Rejected by Todoist (HTTP {})", s["http_code"]);
                    advance(&mut tx, id, "held", Some(&reason))?;
                    tx.execute(
                        "UPDATE pilot.todoist_links SET problem=$3 WHERE kind=$1 AND local_id=$2",
                        &[&w.key.kind(), &w.key.local(), &reason],
                    )?;
                }
                _ => unconfirmed += 1,
            }
        }
    }
    if applied > 0 {
        tx.execute("UPDATE pilot.todoist_account SET last_push=now()", &[])?;
    }
    if delay > 0 {
        pause_for(&mut tx, "rate limited", Some(delay))?;
    } else if unconfirmed > 0 {
        pause_for(&mut tx, "receipt unconfirmed", None)?;
    }
    tx.commit()?;
    Ok(
        json!({"submitted":batch.len(),"accepted":applied,"uncertain":unconfirmed,"cooldown_seconds":delay}),
    )
}
