//! Only fields in this projection can be sent to Todoist. The note, source
//! mail, checklist text and generated task summary never leave PostgreSQL.
use super::*;
use std::collections::{BTreeMap as Map, BTreeSet as Set};

#[derive(Clone, Debug, Eq, PartialEq, PartialOrd, Ord)]
pub(super) enum Key {
    Project(String),
    Section(Uuid),
    Item(Uuid),
}

impl Key {
    pub fn from(kind: &str, local: &str) -> Result<Self> {
        Ok(match kind {
            "project" => Self::Project(local.into()),
            "section" => Self::Section(local.parse()?),
            "item" => Self::Item(local.parse()?),
            _ => bail!("Unknown binding"),
        })
    }
    pub fn kind(&self) -> &'static str {
        match self {
            Self::Project(_) => "project",
            Self::Section(_) => "section",
            Self::Item(_) => "item",
        }
    }
    pub fn local(&self) -> String {
        match self {
            Self::Project(s) => s.clone(),
            Self::Section(id) | Self::Item(id) => id.to_string(),
        }
    }
}
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(super) struct Link {
    pub context: String,
    pub remote: Option<String>,
    pub common: Value,
    pub work: Vec<String>,
    pub checked: Option<i64>,
    pub pending: bool,
    pub problem: Option<String>,
}
pub(super) type Links = Map<Key, Link>;

pub(super) fn links(tx: &mut impl GenericClient) -> Result<Links> {
    tx.query("SELECT kind,local_id,context,remote_id,common,work_seen,checked_version,pending_since IS NOT NULL,problem
        FROM pilot.todoist_links ORDER BY kind,local_id",&[])?.into_iter().map(|r| Ok((
        Key::from(r.get(0),r.get(1))?,
        Link{context:r.get(2),remote:r.get(3),common:r.get(4),work:r.get(5),checked:r.get(6),pending:r.get(7),problem:r.get(8)}
    ))).collect()
}

pub(super) fn save_links(tx: &mut Transaction, old: &Links, links: &Links) -> Result<()> {
    for (key, link) in links {
        if old.get(key) == Some(link) {
            continue;
        }
        ensure!(tx.execute("INSERT INTO pilot.todoist_links AS l
            (kind,local_id,context,remote_id,common,work_seen,checked_version,pending_since,problem)
            VALUES($1,$2,$3,$4,$5,$6,$7,CASE WHEN $8 THEN now() END,$9)
            ON CONFLICT(kind,local_id) DO UPDATE SET remote_id=excluded.remote_id,
            common=excluded.common,work_seen=excluded.work_seen,checked_version=excluded.checked_version,
            pending_since=CASE WHEN $8 THEN coalesce(l.pending_since,now()) END,problem=excluded.problem
            WHERE l.context=excluded.context AND (l.remote_id IS NULL OR l.remote_id=excluded.remote_id)",
            &[&key.kind(),&key.local(),&link.context,&link.remote,&link.common,&link.work,&link.checked,&link.pending,&link.problem])?==1,"Immutable binding changed");
    }
    Ok(())
}

#[derive(Clone, Debug, Serialize)]
pub(super) struct Task {
    pub id: Uuid,
    pub context: String,
    pub key: String,
    pub parent: Option<Uuid>,
    pub section: Option<Uuid>,
    pub revision: i64,
    pub versions: Value,
    pub data: Value,
    pub manual: Vec<String>,
    pub instructed: Vec<String>,
    pub work: Vec<String>,
    pub provisional: bool,
}
impl Task {
    pub fn done(&self) -> bool {
        self.data["completed"] == true
    }
    pub fn valid_title(&self) -> bool {
        self.data["title"].as_str().is_some_and(|s| {
            !s.trim().is_empty() && s.chars().count() <= 350 && !s.chars().any(char::is_control)
        })
    }
    pub fn manual(&self, field: &str) -> bool {
        field == "completed"
            || self
                .manual
                .iter()
                .chain(&self.instructed)
                .any(|f| f == field)
    }
    pub fn version(&self, field: &str) -> i64 {
        self.versions[field].as_i64().unwrap_or_default()
    }
    pub fn new_work(&self, seen: &[String]) -> bool {
        self.work.iter().any(|v| !seen.contains(v))
    }
}

#[derive(Serialize, Default)]
pub(super) struct Catalog {
    pub contexts: Map<String, bool>,
    pub sections: Map<Uuid, (String, String)>,
    pub tasks: Map<Uuid, Task>,
}
impl Catalog {
    pub fn load(tx: &mut Transaction) -> Result<Self> {
        // Match the common lock ordering used by routing and completion.
        tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
        tasks::hierarchy::lock(tx)?;
        let contexts=tx.query("SELECT name,gdpr_strict FROM pilot.contexts WHERE NOT archived ORDER BY name FOR SHARE",&[])?
            .into_iter().map(|r|(r.get(0),r.get(1))).collect();
        let sections=tx.query("SELECT p.id,p.context,p.name FROM pilot.projects p JOIN pilot.contexts c ON p.context=c.name
            WHERE NOT c.archived ORDER BY p.id FOR SHARE OF p",&[])?.into_iter().map(|r|(r.get(0),(r.get(1),r.get(2)))).collect();
        // An instruction stays in this set after consumption. Work tokens
        // detect additions without storing the text in the sync journal.
        let tasks=tx.query("SELECT i.id,i.context,'PILOT-'||i.number,i.parent_id,p.id,i.revision,i.field_versions,
            jsonb_build_object('title',i.title,'priority',i.priority,'scheduled',i.scheduled,
                'deadline',i.deadline::text,'completed',i.completed),i.manual_fields,
            ARRAY(SELECT 'i'||id::text FROM pilot.instructions WHERE issue_id=i.id ORDER BY id)
            || ARRAY(SELECT 'n'||i.note_changed::text WHERE i.note IS NOT NULL AND i.note_changed IS NOT NULL)
            || ARRAY(SELECT 'c'||md5(v->>'text')||'.'||row_number() OVER(PARTITION BY v->>'text')::text
                     FROM jsonb_array_elements(i.checklist) v WHERE v->>'done'='false' ORDER BY 1),
            i.route_message IS NOT NULL OR i.clarification IS NOT NULL,i.instruction_fields
            FROM pilot.issues i JOIN pilot.contexts c ON i.context=c.name
            LEFT JOIN pilot.projects p ON (p.context,p.name)=(i.context,i.project)
            WHERE NOT c.archived AND i.merged_into IS NULL ORDER BY i.id FOR UPDATE OF i",&[])?
            .into_iter().map(|r|(r.get(0),Task{
                id:r.get(0),context:r.get(1),key:r.get(2),parent:r.get(3),section:r.get(4),revision:r.get(5),
                versions:r.get(6),data:r.get(7),manual:r.get(8),work:r.get(9),provisional:r.get(10),
                instructed:r.get(11)
            })).collect();
        Ok(Self {
            contexts,
            sections,
            tasks,
        })
    }

    pub fn provision(&self, links: &mut Links) {
        let mut insert = |key, context: &str| {
            links.entry(key).or_insert_with(|| Link {
                context: context.into(),
                common: json!({}),
                pending: true,
                ..Default::default()
            });
        };
        for context in self.contexts.keys() {
            insert(Key::Project(context.clone()), context);
        }
        for (&id, (context, _)) in &self.sections {
            insert(Key::Section(id), context);
        }
        for task in self.tasks.values() {
            if !task.done() && !task.provisional {
                insert(Key::Item(task.id), &task.context);
            }
        }
    }

    pub fn branch(&self, id: Uuid) -> Set<Uuid> {
        let mut set = Set::from([id]);
        loop {
            let count = set.len();
            for t in self.tasks.values() {
                if t.parent.is_some_and(|p| set.contains(&p)) {
                    set.insert(t.id);
                }
            }
            if set.len() == count {
                return set;
            }
        }
    }

    pub fn depth(&self, id: Uuid) -> usize {
        let mut node = Some(id);
        let mut depth = 0;
        while let Some(p) = node.and_then(|id| self.tasks.get(&id)?.parent) {
            depth += 1;
            if depth > self.tasks.len() {
                break;
            }
            node = Some(p);
        }
        depth
    }

    pub fn preview(&self, inventory: &Inventory, links: &Links) -> Value {
        let mut ready = true;
        let mut need = 0;
        let contexts=self.contexts.iter().map(|(name,strict)|{
            let tasks=self.tasks.values().filter(|t| t.context==*name && !t.done());
            let sections=self.sections.values().filter(|(ctx,_)|ctx==name).count();
            let pending=tasks.clone().filter(|t|t.provisional).count();
            let invalid_titles=tasks.clone().filter(|t|!t.provisional && !t.valid_title()).count();
            let open=tasks.count();
            let link=links.get(&Key::Project(name.clone())).and_then(|l|l.remote.as_ref());
            let collision=link.is_none() && inventory.projects.values().any(|p|p["name_hash"]==hash(name.as_bytes()));
            let invalid=link.is_some_and(|id| !inventory.private(id));
            if link.is_none(){need+=1;}
            let too_many=open>inventory.limits.tasks;
            ready &= !invalid && !collision && !too_many && invalid_titles==0;
            json!({"context":name,"strict":strict,"open":open,"provisional":pending,"sections":sections,
                "overflow":sections.saturating_sub(inventory.limits.sections.min(20)),"bound":link.is_some(),
                "invalid_titles":invalid_titles,
                "same_name":collision,"unsafe_binding":invalid,"task_capacity_exceeded":too_many})
        }).collect::<Vec<_>>();
        let spare = inventory.free_projects();
        json!({"contexts":contexts,"projects_needed":need,"project_capacity":spare,
               "deadlines":inventory.limits.deadlines,"ready":ready && need<=spare && !contexts.is_empty()})
    }
}

#[derive(Clone, Debug, Default, Deserialize, Serialize)]
pub(super) struct Limits {
    pub projects: usize,
    pub sections: usize,
    pub tasks: usize,
    pub deadlines: bool,
}
#[derive(Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub(super) struct Inventory {
    pub projects: Map<String, Value>,
    pub sections: Map<String, Value>,
    pub items: Map<String, Value>,
    pub limits: Limits,
}

impl Inventory {
    pub fn free_projects(&self) -> usize {
        self.limits.projects.saturating_sub(self.projects.len())
    }
    pub fn private(&self, id: &str) -> bool {
        self.projects.get(id).is_some_and(|p| p["private"] == true)
    }

    pub fn apply(&mut self, delta: &Value, links: &Links) -> Result<()> {
        let full = delta["full"].as_bool().context("Missing pull type")?;
        if full {
            self.projects.clear();
            self.sections.clear();
            // The baseline contains only active tasks. Retain the last
            // confirmed completion as history, never infer a new one.
            self.items.retain(|_, r| r["completed"] == true);
            for row in self.items.values_mut() {
                row["absent"] = json!(true);
            }
        }
        if let Some(limits) = delta.get("limits") {
            self.limits = serde_json::from_value(limits.clone())?;
        }
        ensure!(
            self.limits.projects > 0 && self.limits.tasks > 0 && self.limits.sections > 0,
            "Unknown account capacity"
        );
        for (id, p) in delta["projects"].as_object().context("Missing projects")? {
            if p["personal"] == true {
                self.projects.insert(id.clone(), p.clone());
            } else {
                self.projects.remove(id);
            }
        }
        for id in delta["blocked"]
            .as_array()
            .context("Missing privacy check")?
        {
            if let Some(row) = self
                .projects
                .get_mut(id.as_str().context("Invalid project")?)
            {
                row["private"] = json!(false);
            }
        }
        for (name, objects) in [("sections", &mut self.sections), ("items", &mut self.items)] {
            objects.retain(|_, row| {
                row["project_id"]
                    .as_str()
                    .is_some_and(|id| self.projects.get(id).is_some_and(|p| p["private"] == true))
            });
            for (id, patch) in delta[name].as_object().context("Missing task data")? {
                if patch["unavailable"] == true {
                    objects.remove(id);
                    continue;
                }
                let row = objects.entry(id.clone()).or_insert_with(|| json!({}));
                let map = row.as_object_mut().context("Invalid observation")?;
                map.remove("absent");
                map.extend(patch.as_object().context("Invalid task delta")?.clone());
            }
        }
        // Never keep title or date data for an unbound relative, even
        // after a cross-project drag of a formerly managed task.
        let ids: Set<_> = links
            .iter()
            .filter(|(k, _)| matches!(k, Key::Item(_)))
            .filter_map(|(_, l)| l.remote.as_deref())
            .collect();
        for (id, r) in &mut self.items {
            if !ids.contains(id.as_str()) {
                r.as_object_mut().context("Invalid task")?.retain(|k, _| {
                    matches!(
                        k.as_str(),
                        "project_id" | "parent_id" | "section_id" | "completed"
                    )
                });
            }
        }
        Ok(())
    }

    pub fn get(&self, key: &Key, id: &str) -> Option<&Value> {
        match key {
            Key::Project(_) => self.projects.get(id),
            Key::Section(_) => self.sections.get(id),
            Key::Item(_) => self.items.get(id),
        }
    }
}

pub(super) fn bound<'a>(links: &'a Links, key: &Key) -> Option<&'a str> {
    links.get(key)?.remote.as_deref()
}

pub(super) fn safe<'a>(inv: &'a Inventory, links: &Links, key: &Key) -> Option<&'a Value> {
    let link = links.get(key)?;
    let project = bound(links, &Key::Project(link.context.clone()))?;
    if !inv.private(project) {
        return None;
    }
    let row = inv.get(key, link.remote.as_deref()?)?;
    if !matches!(key, Key::Project(_)) && row["project_id"] != project {
        return None;
    }
    if row["archived"] == true || row["recurring"] == true || row["absent"] == true {
        return None;
    }
    Some(row)
}
