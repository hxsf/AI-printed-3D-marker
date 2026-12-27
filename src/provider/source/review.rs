//! A successful build is a tool result. Keep the validated draft private to
//! this live invocation until the model replies, asks or is interrupted.
//! One attempt publishes at most one preview, based on the user's frozen parent.
use super::{
    CadWorker, Host, INVALID, MAX_REPLACEMENTS, ManagedRoot, NATIVE_VERSION, Outcome, Picks,
    Project, RESTART, RepairGrant, Selection, SourceEdit, SourceEngine, SourceGoal,
    SourceObservation, Task, Turn, Work, authorized, hash, progress, verified_tree,
};
use crate::{
    project_runtime::Scope,
    provider::Question,
    snapshot::ValidatedSnapshot,
    source_edit::{BuildJob, MAX_SOURCE_BYTES},
    store::{self, Error, Result, Store},
};
use rusqlite::{TransactionBehavior, params};
use serde::Deserialize;
use serde_json::{Value, json};
use std::sync::Arc;

pub(crate) struct ReviewGrant {
    pub(super) selected: Selection,
    pub(super) binding: Question,
    pub(super) context: Value,
    pub(super) repair: Option<RepairGrant>,
    round: usize,
    last_valid: Option<ValidDraft>,
}

// One checked result per live attempt. A later patch replaces the active
// goal/checkpoint before CAD runs. The older bytes are only meaningful with
// their own input, source intent, part selection and measured receipts.
struct ValidDraft {
    snapshot: Arc<ValidatedSnapshot>,
    base: Value,
    goal: String,
    checkpoint: Option<String>,
    measurements: Vec<Value>,
    round: usize,
}

enum Closing {
    Reviewed(Completion),
    Retained(Option<Completion>),
}

/// The host chooses one authorization domain before preparing a model request.
/// A document never receives project source, and a source task never receives
/// an imported document or its parameter setter.
pub(crate) enum Subject<'a> {
    Source(&'a mut BuildJob),
    Document(&'a mut Value),
}

pub(crate) enum Decision {
    Rebuild,
    Finish(Completion),
}

pub(crate) struct Completion {
    pub(super) result: std::result::Result<Outcome, String>,
    pub(super) measurements: Vec<Value>,
}

pub(super) struct Candidate {
    snapshot: Arc<ValidatedSnapshot>,
    round: usize,
}

// Part numbers are local to this draft's validated inventory. They confer
// no edit authority and cannot be interpreted as parent annotation numbers.
pub(super) fn pair(names: &[String], args: &str) -> Option<[String; 2]> {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Pair {
        first_part: usize,
        second_part: usize,
    }
    if let [a, b] = names {
        return (serde_json::from_str::<Value>(args).ok()? == json!({}))
            .then(|| [a.clone(), b.clone()]);
    }
    let Pair {
        first_part: a,
        second_part: b,
    } = serde_json::from_str(args).ok()?;
    if a == b {
        return None;
    }
    Some([
        names.get(a.checked_sub(1)?)?.clone(),
        names.get(b.checked_sub(1)?)?.clone(),
    ])
}

impl Candidate {
    pub(super) async fn measure(
        &self,
        store: &Arc<Store>,
        row: &Value,
        project: &Project,
        cad: &CadWorker,
        parts: [String; 2],
        scope: Option<&Scope>,
    ) -> std::result::Result<Value, &'static str> {
        if parts[0] == parts[1] || !parts.iter().all(|p| project.picks.part_names().contains(p)) {
            return Err(INVALID);
        }
        let checked = match cad
            .candidate_interference(store.clone(), self.snapshot.clone(), parts.clone(), scope)
            .await
        {
            Ok(checked) => checked,
            Err(error) => return super::measurement::unavailable("check_interference", error),
        };
        if checked["cad_identity"] != project.identity {
            return Err(RESTART);
        }
        let (message, mut receipt) = super::measurement::describe(&checked, project, &parts)?;
        receipt["draft"] = json!(self.round);
        let id = row["id"].as_str().ok_or(RESTART)?;
        let sid = row["session_id"].as_str().ok_or(RESTART)?;
        let db = store.connection().map_err(|_| RESTART)?;
        let frozen = store::fence(&db, id, project.revision, true).map_err(|_| RESTART)?;
        if frozen["goal"] != row["goal"] || frozen["checkpoint"] != row["checkpoint"] {
            return Err(RESTART);
        }
        store::event(
            &db,
            sid,
            id,
            None,
            "progress",
            json!({"input_revision":project.revision,
            "stage":"source_tool","tool":"check_interference",
            "message":format!("草稿 {} · {message}",self.round)}),
        )
        .map_err(|_| RESTART)?;
        Ok(receipt)
    }
}

const INTERRUPTED: &str = "已保存通过校验的预览。模型未完成复核，可从此版本继续。";

impl ReviewGrant {
    pub(crate) fn can_repair(&self) -> bool {
        self.repair.is_some()
    }

    pub(super) fn start(
        selected: Selection,
        binding: Question,
        input: &Value,
        observations: Value,
        mut measurements: Vec<Value>,
    ) -> Self {
        let mut context = json!({});
        for key in [
            "text",
            "clarification",
            "design_defaults",
            "previous_turn",
            "approved_scope",
            "redo",
        ] {
            if let Some(v) = input.get(key) {
                context[key] = v.clone();
            }
        }
        if let Some(revision) = input.get("revision") {
            context["parent"] = observations;
            context["parent"]["revision"] = revision.clone();
            if let Some(picks) = input.get("picks") {
                context["parent"]["picks"] = picks.clone();
            }
            // A clarification may have restored previous observations. They
            // remain evidence about the parent, never about the new solid.
            let mut facts: Vec<_> = ["gaps", "earlier_measurements"]
                .iter()
                .filter_map(|key| input[*key].as_array())
                .flatten()
                .cloned()
                .collect();
            facts.extend(input.get("measurement").cloned());
            facts.append(&mut measurements);
            if !facts.is_empty() {
                context["parent"]["measurements"] =
                    json!(&facts[facts.len().saturating_sub(super::RECENT_MEASUREMENTS)..]);
            }
        }
        Self {
            selected,
            binding,
            context,
            repair: None,
            round: 0,
            last_valid: None,
        }
    }

    pub(crate) async fn advance(
        &mut self,
        store: &Arc<Store>,
        snapshot: Arc<ValidatedSnapshot>,
        subject: Subject<'_>,
        cad: Option<Arc<CadWorker>>,
        scope: Option<&Scope>,
    ) -> Result<Decision> {
        // A new patch must authorize its own, current bytes. Never carry a
        // repair window across a successful build or into document edits.
        self.repair = None;
        self.round += 1;
        let id = &self.binding.attempt_id;
        let rev = self.binding.revision;
        let document = matches!(subject, Subject::Document(_));
        let tool = if document {
            "set_box_dimension"
        } else if self.round == 1 && self.context.get("parent").is_none() {
            "create_and_build"
        } else {
            "patch_and_build"
        };
        let (row, delta) = {
            let db = store.connection()?;
            let (row, delta) = store.check_snapshot(&db, id, rev, !document, &snapshot)?;
            if (row["goal"] == crate::fcstd::GOAL) != document || !super::may_observe(&db, id, &row)
            {
                return Err(Error::missing());
            }
            store::event(
                &db,
                &self.binding.session_id,
                id,
                None,
                "progress",
                json!({
                    "stage":"source_tool","input_revision":rev,
                    "tool":tool,
                    "message":format!("草稿 {} 已构建，正在将实际几何结果交回模型。",self.round)
                }),
            )?;
            (row, delta)
        };
        // Replace only after the full archive checks, never merely because
        // a CAD process exited successfully or returned a plausible manifest.
        self.last_valid = Some(ValidDraft {
            snapshot: snapshot.clone(),
            base: row["base_preview_id"].clone(),
            goal: row["goal"].as_str().ok_or_else(Error::missing)?.to_owned(),
            checkpoint: (!row["checkpoint"].is_null()).then(|| row["checkpoint"].to_string()),
            measurements: Vec::new(),
            round: self.round,
        });
        let native = snapshot.identity["version"] == NATIVE_VERSION;
        let index: Value = serde_json::from_slice(
            &snapshot
                .artifacts
                .iter()
                .find(|a| a.name == "geometry-index.json")
                .ok_or_else(Error::missing)?
                .bytes,
        )?;
        let mut input = self.context.clone();
        input["revision"] = json!(rev);
        input["units"] = json!("mm");
        input["built"] = json!({"tool":tool,"ok":true,"draft":self.round});
        let (picks, files) = match &subject {
            Subject::Source(job) => {
                input["files"] = json!(job.files.keys().collect::<Vec<_>>());
                input["_change_limit"] = json!(MAX_REPLACEMENTS);
                if let Some(mut change) = delta {
                    change.as_object_mut().unwrap().remove("base_preview_id");
                    input["built"]["from_parent"] = change;
                }
                if native {
                    input["model_lines"] = json!(job.files["model.py"].lines().count());
                }
                (
                    Picks::resolve("", &index, &snapshot.manifest, std::iter::empty())?,
                    job.files.clone(),
                )
            }
            Subject::Document(edit) => {
                let part = edit["part"].as_str().ok_or_else(Error::missing)?;
                let names = crate::snapshot::indexed_parts(
                    &index,
                    snapshot.identity["part_id"]
                        .as_str()
                        .ok_or_else(Error::missing)?,
                )?
                .into_iter()
                .map(str::to_owned)
                .collect();
                let picks = Picks::from_geometry(
                    "",
                    &index,
                    &snapshot.manifest,
                    std::iter::empty(),
                    names,
                )?;
                input["imported"] = json!(true);
                input["selected_box"] = json!({"part":part,"field":edit["field"],"mm":snapshot.parameters["boxes"][part]});
                input["built"]["from_parent"] = json!({"target_part":part,"field":edit["field"],"before_mm":edit["expected_mm"],"after_mm":edit["value_mm"]});
                (picks, Default::default())
            }
        };
        if picks.multipart() && cad.is_some() {
            input["can_measure"] = json!(true);
        }
        input["model"] = picks.inspect_model(rev);
        if input.get("approved_scope").is_some() {
            input["model"]["edit_scope"] = json!("refine within approved_scope on the same parent");
        } else if !document && self.context.get("parent").is_none() && picks.multipart() {
            input["model"]["edit_scope"] = json!("refine this unarchived first design");
        }
        let work = Work {
            task: Task::Review,
            input,
            project: Some(Project {
                files,
                native_parameters: native.then(|| snapshot.parameters.clone()),
                revision: rev,
                picks,
                correction: None,
                identity: snapshot.identity.clone(),
            }),
        };
        let candidate = Candidate {
            snapshot,
            round: self.round,
        };
        let live = Turn::begin(store, id, rev)?;
        let host = Host {
            store,
            row: &row,
            selected: &self.selected,
            cad: cad.as_deref(),
            candidate: Some(&candidate),
            live: &live,
            work: &work,
            reads: Default::default(),
            inspections: Default::default(),
            measurements: Default::default(),
            permitted: Default::default(),
        };
        let result = host.execute(scope).await;
        let prior = host.observations();
        let measurements = host.measurements.into_inner().unwrap();
        if let Some(draft) = &mut self.last_valid {
            draft.measurements.clone_from(&measurements);
        }
        match (subject, result) {
            (
                Subject::Source(job),
                Ok(Outcome::Build {
                    edit,
                    target_pick: None,
                    intent,
                }),
            ) => {
                self.repair = self
                    .refine(store, &row, job, edit, intent)?
                    .filter(|_| native);
            }
            (Subject::Document(edit), Ok(Outcome::BoxCopy(change))) => {
                let db = store.connection()?;
                let frozen = store::fence(&db, id, rev, true)?;
                let (parent, ..) = crate::fcstd::Target::bound(&db, &frozen)?;
                let state = self.selected.config.lock().unwrap();
                if state
                    .as_ref()
                    .is_none_or(|c| c.version != self.selected.version)
                {
                    return Err(Error::missing());
                }
                *edit = parent.refine(edit, serde_json::from_value(change)?)?;
            }
            (_, other) => {
                return Ok(Decision::Finish(Completion {
                    result: other,
                    measurements,
                }));
            }
        }
        self.context["previous_draft"] = prior;
        self.context["previous_draft"]["draft"] = json!(self.round);
        self.context["previous_draft"]["measurements"] = json!(measurements);
        Ok(Decision::Rebuild)
    }

    // Apply a bounded read-based patch to the current draft, then collapse
    // it against the original commit. Never perform a new target lookup.
    fn refine(
        &self,
        store: &Store,
        expected: &Value,
        job: &mut BuildJob,
        edit: SourceEdit,
        intent: Option<String>,
    ) -> Result<Option<RepairGrant>> {
        let id = &self.binding.attempt_id;
        let path = edit.path();
        crate::source_edit::validate_edit(&edit)?;
        let draft = job.files.get(path).ok_or_else(Error::missing)?;
        let next = edit.apply(Some(draft))?;
        if job.files.values().map(String::len).sum::<usize>() - draft.len() + next.len()
            > MAX_SOURCE_BYTES
        {
            return Err(Error::invalid("草稿超过项目源码大小限制"));
        }
        let mut db = store.connection()?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let row = store::fence(&tx, id, self.binding.revision, true)?;
        if row["goal"] != expected["goal"]
            || row["checkpoint"] != expected["checkpoint"]
            || !authorized(&tx, id, &row)
        {
            return Err(Error::missing());
        }
        let state = self.selected.config.lock().unwrap();
        if state
            .as_ref()
            .is_none_or(|c| c.version != self.selected.version)
        {
            return Err(Error::missing());
        }
        let repair = if let Some(base) = row["base_preview_id"].as_str() {
            let mut goal = row["goal"]
                .as_str()
                .and_then(SourceGoal::read)
                .ok_or_else(Error::missing)?;
            let (commit, tree) =
                verified_tree(store.root(), &tx, base)?.ok_or_else(Error::missing)?;
            if commit != goal.source_commit_id || goal.parameter.is_some() || goal.text.is_some() {
                return Err(Error::missing());
            }
            let original = tree
                .files
                .get(&format!("source/{path}"))
                .and_then(|b| std::str::from_utf8(b).ok())
                .ok_or_else(Error::missing)?;
            let applied = goal
                .edits
                .iter()
                .find(|e| e.path() == path)
                .map(|e| e.apply(Some(original)))
                .transpose()?;
            if applied.as_deref().unwrap_or(original) != draft {
                return Err(Error::missing());
            }
            goal.edits.retain(|e| e.path() != path);
            if next != original {
                goal.edits.push(compose(path, original, &next)?);
            }
            if intent.is_some() {
                goal.model_intent = intent;
            }
            goal.validate()?;
            let frozen_goal = serde_json::to_string(&goal)?;
            tx.execute(
                "UPDATE attempts SET goal=?1 WHERE id=?2",
                params![frozen_goal, id],
            )?;
            RepairGrant::edit(base, &frozen_goal, &edit, draft, &next)
        } else {
            if path != "model.py" || row["checkpoint"]["model_py"] != *draft {
                return Err(Error::missing());
            }
            let engine: SourceEngine = serde_json::from_value(row["checkpoint"]["engine"].clone())?;
            let root = ManagedRoot::new(engine, next.clone())
                .ok_or_else(|| Error::invalid("首件源码无效或超过 64 KiB"))?;
            tx.execute(
                "UPDATE attempts SET checkpoint=?1 WHERE id=?2",
                params![serde_json::to_string(&root)?, id],
            )?;
            Some(RepairGrant::root())
        };
        progress(
            &tx,
            &row,
            &format!("根据草稿 {} 的结果继续修改 {path}，重新构建。", self.round),
            SourceObservation::PatchSource {
                path: path.into(),
                sha256: hash(next.as_bytes()),
            },
        )?;
        tx.commit()?;
        job.files.insert(path.to_owned(), next);
        Ok(repair)
    }

    pub(crate) fn has_draft(&self) -> bool {
        self.last_valid.is_some()
    }

    pub(crate) fn archive(self, store: &Store, completion: Completion) -> Result<Value> {
        self.close(store, Closing::Reviewed(completion))
    }

    // A failed refinement can never authorize a different attempt, upload,
    // source branch or part. Cancellation and stale writes are terminal.
    pub(crate) fn retain(
        self,
        store: &Store,
        failure: Error,
        answer: Option<Completion>,
    ) -> Result<Value> {
        if !self.has_draft() || matches!(failure.status, 401 | 403 | 404 | 409) {
            return Err(failure);
        }
        self.close(store, Closing::Retained(answer))
    }

    fn close(self, store: &Store, closing: Closing) -> Result<Value> {
        let saved = self.last_valid.ok_or_else(Error::missing)?;
        let snapshot = &saved.snapshot;
        let id = &self.binding.attempt_id;
        let sid = &self.binding.session_id;
        let rev = self.binding.revision;
        let mut db = store.connection()?;
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let mut row = store::fence(&tx, id, rev, true)?;
        let retained = matches!(closing, Closing::Retained(_));
        if row["session_id"] != *sid || row["base_preview_id"] != saved.base {
            return Err(Error::missing());
        }
        if retained {
            // This transaction also writes the preview, its source commit,
            // review outcome and terminal event. No intermediate rollback
            // can become visible, even if a later archive check fails.
            if !super::may_observe(&tx, id, &row)
                || (row["goal"] == crate::fcstd::GOAL) != (saved.goal == crate::fcstd::GOAL)
            {
                return Err(Error::missing());
            }
            tx.execute(
                "UPDATE attempts SET goal=?1, checkpoint=?2 WHERE id=?3",
                params![saved.goal, saved.checkpoint, id],
            )?;
            row = store::fence(&tx, id, rev, true)?;
        }
        let source = row["goal"] != crate::fcstd::GOAL;
        if source {
            if !authorized(&tx, id, &row) {
                return Err(Error::missing());
            }
        } else {
            let (parent, ..) = crate::fcstd::Target::bound(&tx, &row)?;
            if snapshot.parameters != parent.expected_parameters(&snapshot.manifest["box_edit"])? {
                return Err(Error::missing());
            }
        }
        crate::step_import::reject_generic(&tx, id)?;
        let preview = store.archive_validated(&tx, id, rev, false, source, snapshot)?;
        let pid = preview["id"].as_str().ok_or_else(Error::missing)?;
        let (response, measurements) = match closing {
            Closing::Reviewed(done) => (done.result, done.measurements),
            Closing::Retained(done) => (
                done.map(|d| d.result)
                    .unwrap_or_else(|| Err(INTERRUPTED.to_owned())),
                saved.measurements,
            ),
        };
        for mut receipt in measurements {
            receipt.as_object_mut().unwrap().remove("draft");
            let parts = &receipt["parts"];
            let message = format!(
                "修订 {rev} · {} 与 {} · 交集体积 {} mm³，最小间隙{}。",
                parts[0].as_str().unwrap_or(""),
                parts[1].as_str().unwrap_or(""),
                receipt["volume_mm3"],
                receipt["minimum_gap_mm"]
                    .as_f64()
                    .map_or_else(|| "未知".into(), |v| format!(" {v} mm"))
            );
            store::event(
                &tx,
                sid,
                id,
                Some(pid),
                "progress",
                json!({"input_revision":rev,
                "stage":"model_reply","message":message,"measured_preview_id":pid,"measurement":receipt}),
            )?;
        }
        let state = self.selected.config.lock().unwrap();
        let active = state
            .as_ref()
            .filter(|c| c.version == self.selected.version);
        let result = if active.is_some() {
            response
        } else {
            Err(RESTART.to_string())
        };
        if retained {
            store::event(
                &tx,
                sid,
                id,
                Some(pid),
                "progress",
                json!({
                    "input_revision": rev, "stage": "model_reply", "build_review": "draft",
                    "draft": saved.round,
                    "message": format!("后续修改未完成，已保留通过校验的第 {} 稿。可查看、下载或选此版继续修改。", saved.round),
                }),
            )?;
        }
        match result {
            Ok(Outcome::Ask(question, mut resume)) => {
                // Draft reads refer to the precise bytes just archived. Parent
                // picks, selection rights and measurements never carry over.
                let map = resume.as_object_mut().ok_or_else(Error::missing)?;
                map.remove("redo");
                map.remove("geometry");
                map.remove("gaps");
                // Only the final draft becomes the archived answer target.
                if let Some(receipt) = map.get_mut("measurement").and_then(Value::as_object_mut) {
                    receipt.remove("draft");
                }
                if let Some(receipts) = map
                    .get_mut("earlier_measurements")
                    .and_then(Value::as_array_mut)
                {
                    for receipt in receipts.iter_mut().filter_map(Value::as_object_mut) {
                        receipt.remove("draft");
                    }
                }
                map.insert("pick_count".into(), json!(0));
                let checkpoint = json!({"schema":crate::contract::CLARIFICATION_SCHEMA, "question":question,
                    "message_id":self.binding.message_id,"provider_tool":"ask","after_build_preview_id":pid,
                    "need":crate::contract::ClarificationNeed::SourceQuestion});
                crate::message_source::pause_for_answer(&tx, &row, checkpoint)?;
                active
                    .ok_or_else(Error::missing)?
                    .suspend(&tx, &self.binding, resume)?;
            }
            other => {
                let (message, reply) = match other {
                    Ok(Outcome::Reply(text)) if !text.trim().is_empty() => (text, true),
                    _ => (INTERRUPTED.into(), false),
                };
                if !retained || reply {
                    let mut body =
                        json!({"input_revision":rev,"stage":"model_reply","message":message});
                    if !retained {
                        body["build_review"] = json!(if reply { "reply" } else { "incomplete" });
                    }
                    let event = store::event(&tx, sid, id, Some(pid), "progress", body)?;
                    if reply {
                        tx.execute(
                            "UPDATE model_turns SET reply_event_id=?1 WHERE attempt_id=?2",
                            params![event["id"].as_i64().ok_or_else(Error::missing)?, id],
                        )?;
                    }
                }
                let outcome = if retained {
                    "draft"
                } else if reply {
                    "completed"
                } else {
                    "review_incomplete"
                };
                store::finish_attempt_as(&tx, id, sid, "completed", outcome)?;
            }
        }
        tx.commit()?;
        Ok(preview)
    }
}

// This is only the server's local record of already-checked edits. Do not
// send the intervening source to the provider. Expand to unique line context
// if a small token also occurs elsewhere in the original file.
pub(super) fn compose(path: &str, old: &str, new: &str) -> Result<SourceEdit> {
    let mut start = old
        .bytes()
        .zip(new.bytes())
        .take_while(|(a, b)| a == b)
        .count();
    while !old.is_char_boundary(start) {
        start -= 1;
    }
    let mut tail = old[start..]
        .bytes()
        .rev()
        .zip(new[start..].bytes().rev())
        .take_while(|(a, b)| a == b)
        .count();
    while !old.is_char_boundary(old.len() - tail) {
        tail -= 1;
    }
    if !crate::source_edit::unique_fragment(old, &old[start..old.len() - tail]) {
        start = old[..start].rfind('\n').map_or(0, |n| n + 1);
        tail = old[old.len() - tail..]
            .find('\n')
            .map_or(0, |n| tail - n - 1);
        if !crate::source_edit::unique_fragment(old, &old[start..old.len() - tail]) {
            start = 0;
            tail = 0;
        }
    }
    let edit = SourceEdit::Replace {
        path: path.into(),
        before: old[start..old.len() - tail].into(),
        after: new[start..new.len() - tail].into(),
    };
    if edit.apply(Some(old))? != new {
        return Err(Error::missing());
    }
    Ok(edit)
}
