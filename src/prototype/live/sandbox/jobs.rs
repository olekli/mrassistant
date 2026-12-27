use super::*;

pub(super) struct Job {
    id: Uuid,
    lease: Uuid,
    workspace: Uuid,
    context: String,
    tool: Tool,
    scheduled: Instant,
}

fn input_name(index: usize, filename: &str) -> String {
    let extension = filename
        .rsplit_once('.')
        .map(|(_, s)| s.to_ascii_lowercase())
        .unwrap_or_default();
    let suffix = match extension.as_str() {
        "txt" | "csv" | "json" | "xml" | "pdf" | "xlsx" | "xls" | "ods" | "zip" | "tar" | "gz"
        | "bz2" | "xz" | "tsv" | "html" | "rtf" | "docx" | "odt" | "bin" | "eml" | "md" => {
            extension.as_str()
        }
        _ => "dat",
    };
    format!("{:02}.{suffix}", index + 1)
}

fn valid_inputs(ids: &[String]) -> bool {
    (1..=4).contains(&ids.len())
        && ids.iter().collect::<HashSet<_>>().len() == ids.len()
        && ids
            .iter()
            .all(|id| id.len() == 64 && id.bytes().all(|c| matches!(c,b'0'..=b'9'|b'a'..=b'f')))
}

fn command_timeout(requested: Option<u64>, reusable: bool) -> Result<u64> {
    let (default, maximum) = if reusable { (30, 120) } else { (10, 12) };
    let seconds = requested.unwrap_or(default);
    ensure!(
        (1..=maximum).contains(&seconds),
        "Invalid timeout_seconds. Expected an integer from 1 to {maximum}, received {seconds}. Default is {default}."
    );
    Ok(seconds)
}

fn safe_output(output: &wire::Output) -> Result<Value> {
    let (out, err) = output.decode()?;
    fn clean(raw: &[u8]) -> String {
        String::from_utf8_lossy(raw)
            .chars()
            .map(|ch| match ch {
                '\n' | '\t' => ch,
                '\u{202a}'..='\u{202e}'
                | '\u{2066}'..='\u{2069}'
                | '\u{200b}'..='\u{200f}'
                | '\u{061c}' => '�',
                c if c.is_control() => '�',
                c => c,
            })
            .collect()
    }
    let out = clean(&out);
    let err = clean(&err);
    let budget = 12000;
    let n = out.chars().count();
    let e = err.chars().count();
    let out_cap = budget - e.min(budget / 2);
    let err_cap = budget - n.min(out_cap);
    Ok(json!({"exit_code":output.exit_code,
        "stdout":out.chars().take(out_cap).collect::<String>(),
        "stderr":err.chars().take(err_cap).collect::<String>(),
        "stdout_truncated":output.stdout_truncated||n>out_cap,
        "stderr_truncated":output.stderr_truncated||e>err_cap}))
}

impl Core {
    pub(super) fn submit(
        &self,
        book: &mut Book,
        access: &Access,
        key: Uuid,
        tool: Tool,
        rid: Uuid,
        hash: String,
    ) -> Result<Value> {
        let lease = &book.leases[&key];
        let context = lease.context.clone();
        let reusable = lease.reusable;
        ensure!(
            lease.used.len() < 512 && (reusable || lease.used.is_empty()),
            EXPIRED
        );
        ensure!(book.queued < CAPACITY, BUSY);
        let (kind, existing) = match &tool {
            Tool::SandboxRun {
                upload_ids,
                workspace_id,
                script,
                timeout_seconds,
            } => {
                ensure!(
                    !script.trim().is_empty()
                        && script.len() <= wire::SCRIPT
                        && !script.contains('\0'),
                    "Use up to 16384 UTF-8 bytes of shell script"
                );
                command_timeout(*timeout_seconds, reusable)?;
                ensure!(
                    matches!((upload_ids,workspace_id),(Some(ids),None) if valid_inputs(ids))
                        || (reusable && upload_ids.is_none() && workspace_id.is_some()),
                    "Choose 1–4 distinct uploads or one existing workspace"
                );
                ("run", *workspace_id)
            }
            Tool::SandboxExport {
                workspace_id,
                filename,
            } => {
                ensure!(
                    reusable && access.config.exports && book.can_publish(),
                    "Export review is unavailable"
                );
                ensure!(
                    wire::filename(filename),
                    "Choose one visible .txt, .csv, .json or .pdf filename in /output of at most 160 UTF-8 bytes."
                );
                ensure!(book.export_count() < 2, "Review pending exports first");
                ("export", Some(*workspace_id))
            }
            _ => bail!(DENIED),
        };
        let id = Uuid::new_v4();
        let now = Instant::now();
        let workspace = if let Some(id) = existing {
            let item = book
                .workspaces
                .get(&id)
                .filter(|w| w.lease == key && !w.closing && w.remaining(access) > 0)
                .context("Workspace expired or unavailable")?;
            ensure!(item.active.is_none(), BUSY);
            id
        } else {
            ensure!(
                !book.workspaces.values().any(|w| w.lease == key),
                "Close the current workspace before changing inputs"
            );
            ensure!(book.workspaces.len() < access.config.max, BUSY);
            Uuid::new_v4()
        };
        let generation = book.generation.context(DENIED)?;
        self.tx
            .try_send(Job {
                id,
                lease: key,
                workspace,
                context,
                tool,
                scheduled: now,
            })
            .map_err(|_| anyhow::anyhow!(BUSY))?;
        book.queued += 1;
        book.workspaces
            .entry(workspace)
            .or_insert_with(|| Workspace {
                id: workspace,
                lease: key,
                owner: Uuid::new_v4(),
                generation,
                born: now,
                last: now,
                active: None,
                closing: false,
                inputs: json!([]),
            })
            .active = Some(id);
        let lease = book.leases.get_mut(&key).unwrap();
        lease.used.insert(rid, (hash, id));
        if lease.history.len() >= HISTORY {
            lease.history.pop_front();
        }
        lease.history.push_back(Receipt {
            id,
            submitted: now,
            workspace,
            kind,
            state: "queued",
            fields: Value::Null,
        });
        book.status(&book.leases[&key], access, Some(id))
    }

    fn validate(&self, job: &Job) -> Result<(Access, Workspace)> {
        let access = self.checked(&job.context)?;
        let book = self.lock()?;
        let lease = book.authorize(job.lease, &job.context, &access)?;
        ensure!(
            lease.reusable || job.scheduled.elapsed().as_secs() < 15,
            EXPIRED
        );
        let w = book
            .workspaces
            .get(&job.workspace)
            .filter(|w| {
                !w.closing
                    && w.active == Some(job.id)
                    && w.lease == job.lease
                    && w.remaining(&access) > 0
            })
            .context(EXPIRED)?;
        ensure!(
            book.generation == Some(w.generation) && book.ready(),
            DENIED
        );
        if matches!(job.tool, Tool::SandboxExport { .. }) {
            ensure!(book.can_publish() && access.config.exports, DENIED);
        }
        Ok((access, w.clone()))
    }

    fn mark(&self, job: &Job, status: &'static str) -> Result<()> {
        let mut book = self.lock()?;
        let entry = book
            .leases
            .get_mut(&job.lease)
            .and_then(|l| l.history.iter_mut().find(|r| r.id == job.id && r.pending()))
            .context(EXPIRED)?;
        entry.state = status;
        Ok(())
    }

    fn perform(&self, job: &Job) -> Result<Reply> {
        let (access, w) = self.validate(job)?;
        let reusable = access.config.reusable;
        let (command, seconds) = match &job.tool {
            Tool::SandboxRun {
                upload_ids,
                script,
                timeout_seconds,
                ..
            } => {
                if let Some(ids) = upload_ids {
                    self.mark(job, "staging")?;
                    let mut files = vec![];
                    let mut mapping = vec![];
                    let mut total = 0;
                    for (n, id) in ids.iter().enumerate() {
                        self.validate(job)?;
                        let (name, blob) = self.source.upload_snapshot(&job.context, id).context(
                            "Upload unavailable, changed or over 10 MiB. List uploads again.",
                        )?;
                        total += blob.size;
                        ensure!(total <= wire::TOTAL, "Keep combined uploads within 20 MiB");
                        let staged = input_name(n, &name);
                        mapping.push(json!({"path":format!("/input/{staged}"),"filename":name,"size":blob.size,"sha256":blob.sha256,"upload_id":id}));
                        files.push(wire::Input { name: staged, blob });
                    }
                    self.validate(job)?;
                    let req = w.rpc(Uuid::new_v4(), Command::Stage { files });
                    let result = self
                        .controller
                        .call(&req, if reusable { 65 } else { 14 })
                        .unwrap_or(Reply::Unknown);
                    if !matches!(result, Reply::Staged) {
                        return Ok(result);
                    }
                    self.lock()?
                        .workspaces
                        .get_mut(&w.id)
                        .context(EXPIRED)?
                        .inputs = Value::Array(mapping);
                }
                let mut limit = command_timeout(*timeout_seconds, reusable)?;
                if !reusable {
                    limit = limit.min(14u64.saturating_sub(job.scheduled.elapsed().as_secs()));
                    if limit == 0 {
                        return Ok(Reply::TimedOut);
                    }
                }
                (
                    Command::Run {
                        script: script.clone(),
                        timeout_seconds: limit,
                    },
                    limit + 6,
                )
            }
            Tool::SandboxExport { filename, .. } => (
                Command::Snapshot {
                    filename: filename.clone(),
                },
                18,
            ),
            _ => bail!(DENIED),
        };
        self.mark(job, "running")?;
        self.validate(job)?;
        let request = w.rpc(job.id, command);
        // A broken stream never leads to a second dispatch. Ask the same
        // controller generation for the original receipt once, then retire it.
        let result = match self.controller.call(&request, seconds) {
            Ok(reply) => reply,
            Err(_) => self
                .controller
                .call(&w.rpc(job.id, Command::Status), 3)
                .unwrap_or(Reply::Unknown),
        };
        Ok(result)
    }

    pub(super) fn execute(&self, job: Job) {
        if let Ok(mut book) = self.lock() {
            book.queued = book.queued.saturating_sub(1);
        }
        let result = self.perform(&job);
        let mut snapshot = None;
        let (mut state, mut fields) = match result {
            Ok(Reply::Completed { output }) if matches!(job.tool, Tool::SandboxRun { .. }) => {
                match safe_output(&output) {
                    Ok(data) => ("completed", data),
                    Err(_) => ("unknown", json!({})),
                }
            }
            Ok(Reply::Snapshot { blob })
                if matches!(job.tool, Tool::SandboxExport { .. }) && blob.verify().is_ok() =>
            {
                snapshot = Some(blob);
                ("pending_review", json!({}))
            }
            Ok(Reply::Rejected) if matches!(job.tool, Tool::SandboxExport { .. }) => (
                "failed",
                json!({"reason":"Select an existing, unlinked regular output file up to 10 MiB."}),
            ),
            Ok(Reply::TimedOut) => ("timed_out", json!({})),
            Ok(Reply::Expired) => ("expired", json!({})),
            Ok(Reply::Busy) => ("busy", json!({})),
            Ok(_) => (
                "unknown",
                json!({"reason":"Control stream interrupted. Command outcome unknown. Do not retry automatically."}),
            ),
            Err(e) => {
                // Only expose known validation errors, never transport diagnostics.
                let message = e.to_string();
                let reason = if message.starts_with("Upload unavailable")
                    || message.starts_with("Keep combined")
                {
                    message.as_str()
                } else {
                    "Workspace no longer available"
                };
                ("failed", json!({"reason":reason}))
            }
        };
        let elapsed = job.scheduled.elapsed().as_millis() as u64;
        let access = self.validate(&job).ok().map(|(a, _)| a);
        let Ok(mut book) = self.lock() else { return };
        let Some(workspace) = book.workspaces.get_mut(&job.workspace) else {
            return;
        };
        if workspace.closing || workspace.active != Some(job.id) {
            return;
        }
        let mut close = access.as_ref().is_none_or(|a| !a.config.reusable);
        if access.is_none() {
            state = "expired";
            fields = json!({});
            snapshot = None;
        }
        let retryable_export = matches!(job.tool, Tool::SandboxExport { .. }) && state == "failed";
        close |= !(matches!(state, "completed" | "pending_review") || retryable_export);
        workspace.closing = close;
        workspace.active = None;
        workspace.last = Instant::now();
        if let (Some(blob), Some(access), Tool::SandboxExport { filename, .. }) =
            (snapshot, access, &job.tool)
        {
            if book.exports.iter().filter(|e| e.pending()).count() < 2
                && book.can_publish()
                && access.config.exports
            {
                book.capture(
                    job.id,
                    job.context.clone(),
                    access.revision,
                    filename.clone(),
                    blob,
                );
            } else {
                state = "failed";
                fields = json!({"reason":"Export review no longer available"});
            }
        }
        if !matches!(state, "completed" | "pending_review") {
            book.failures += 1;
        }
        fields["duration_ms"] = json!(elapsed);
        if let Some(r) = book
            .leases
            .get_mut(&job.lease)
            .and_then(|l| l.history.iter_mut().find(|r| r.id == job.id && r.pending()))
        {
            r.fields = fields;
            r.state = state;
        }
        eprintln!(
            "Sandbox operation={} outcome={state} elapsed_ms={elapsed}",
            job.id
        );
    }

    pub(super) fn supervise(&self) {
        let mut next = Instant::now();
        loop {
            let config = Config::read(&self.config_path).ok();
            let Ok(mut book) = self.lock() else { return };
            book.enabled = config.as_ref().is_some_and(|c| c.enabled);
            book.exports_enabled = config.as_ref().is_some_and(|c| c.enabled && c.exports);
            let mut active: HashSet<_> = book.leases.values().map(|l| l.context.clone()).collect();
            active.extend(
                book.exports
                    .iter()
                    .filter(|e| e.pending())
                    .map(|e| e.context.clone()),
            );
            drop(book);
            for context in active {
                let Ok(access) = self.checked(&context) else {
                    continue;
                };
                let Ok(mut book) = self.lock() else { return };
                let revoke = book
                    .leases
                    .iter()
                    .filter(|(_, l)| {
                        l.context == context
                            && (l.revision != access.revision
                                || l.reusable != access.config.reusable
                                || l.issued.elapsed().as_secs() >= wire::LIFETIME
                                // The pod may have been destroyed before a
                                // single-command bridge has read its result.
                                || (!l.reusable && l.history.front().is_some_and(|r| {
                                    r.submitted.elapsed().as_secs() >= 15
                                })))
                    })
                    .map(|(id, _)| *id)
                    .collect::<Vec<_>>();
                for key in revoke {
                    book.remove_lease(key)
                }
                book.expire_exports(&context, &access);
            }
            let (enabled, closing, keep) = {
                let Ok(mut book) = self.lock() else { return };
                let mut closing = vec![];
                let mut keep = vec![];
                let enabled = book.enabled;
                let mut expired = Vec::new();
                for w in book.workspaces.values_mut() {
                    if !enabled
                        || config.as_ref().is_none_or(|c| {
                            w.born.elapsed().as_secs() >= c.life
                                || w.last.elapsed().as_secs() >= c.idle
                                || (!c.reusable && w.born.elapsed().as_secs() >= 15)
                        })
                    {
                        w.closing = true;
                        expired.push(w.id);
                    }
                    if w.closing {
                        closing.push(w.clone())
                    } else {
                        keep.push(w.id)
                    }
                }
                for l in book.leases.values_mut() {
                    for r in &mut l.history {
                        if expired.contains(&r.workspace) && r.pending() {
                            r.state = "expired";
                        }
                    }
                }
                (enabled, closing, keep)
            };
            for w in closing {
                let result = self
                    .controller
                    .call(&w.rpc(Uuid::new_v4(), Command::Close), 3);
                if matches!(result, Ok(Reply::Closed | Reply::Expired))
                    && let Ok(mut book) = self.lock()
                {
                    book.workspaces.remove(&w.id);
                }
            }
            if enabled && Instant::now() >= next {
                if let Ok(Reply::Ready {
                    generation,
                    cleanup_age,
                    ..
                }) = self
                    .controller
                    .call(&Request::Health { keep: Some(keep) }, 3)
                    && let Ok(mut book) = self.lock()
                {
                    if book.generation.is_some_and(|old| old != generation) {
                        book.leases.clear();
                        book.exports.clear();
                        book.workspaces.clear();
                    }
                    book.generation = Some(generation);
                    book.cleanup_age = cleanup_age;
                    book.health = Some(Instant::now());
                }
                next = Instant::now() + Duration::from_secs(4);
            }
            thread::sleep(Duration::from_millis(750));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use base64::{Engine, engine::general_purpose::STANDARD};

    #[test]
    fn timeout_errors_match_the_workspace_limits() {
        for (reusable, default, maximum) in [(true, 30, 120), (false, 10, 12)] {
            assert_eq!(command_timeout(None, reusable).unwrap(), default);
            assert_eq!(command_timeout(Some(maximum), reusable).unwrap(), maximum);
            for value in [0, maximum + 1] {
                let error = command_timeout(Some(value), reusable).unwrap_err();
                assert_eq!(
                    error.to_string(),
                    format!(
                        "Invalid timeout_seconds. Expected an integer from 1 to {maximum}, received {value}. Default is {default}."
                    )
                );
            }
        }
    }

    #[test]
    fn bounded_escaped_streams_and_input_names() {
        assert_eq!(input_name(0, "../../$name.PDF"), "01.pdf");
        assert_eq!(input_name(1, "a.py"), "02.dat");
        assert!(!valid_inputs(&["f".repeat(64), "f".repeat(64)]));
        let out = wire::Output {
            stdout: STANDARD.encode("a".repeat(20000)),
            stderr: STANDARD.encode("\u{1b}hidden\u{202e}"),
            exit_code: 4,
            stdout_truncated: false,
            stderr_truncated: false,
        };
        let value = safe_output(&out).unwrap();
        assert_eq!(value["stderr"], "�hidden�");
        assert_eq!(value["stdout_truncated"], true);
        assert_eq!(value["stdout"].as_str().unwrap().len(), 11992);
    }
}
