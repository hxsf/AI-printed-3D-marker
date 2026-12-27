//! A typed failure can reopen the exact live FreeCAD draft for bounded reads
//! and edits. Failed geometry and stale read permissions never enter an archive.
use super::{
    Host, MAX_REPLACEMENTS, Outcome, Picks, Project, ReviewGrant, Task, Turn, Work, authorized,
    progress, review::Completion, windows::native_window,
};
use crate::{
    snapshot::hash,
    source_edit::{
        BuildJob, MAX_SOURCE_BYTES, SourceEdit, SourceGoal, SourceObservation, validate_edit,
    },
    source_project::{ENTRYPOINT, ManagedRoot, SourceEngine},
    store::{self, Error, Result, Store},
};
use rusqlite::params;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{collections::BTreeMap, num::NonZeroUsize, ops::Range, sync::LazyLock};

// Compiled from the same immutable file as the isolated native runner.
// Never trust a runner or a project to provide tool instructions or limits.
pub(super) static NATIVE_SUPPORT: LazyLock<Value> = LazyLock::new(|| {
    let mut support: Value = serde_json::from_str(include_str!(
        "../../../cad_samples/source_runner/native_support.json"
    ))
    .expect("native FreeCAD runner contract");
    support["limits"]["root_model_py_bytes"] = json!(ManagedRoot::MAX_FILE_BYTES);
    support["snapshot_limits"] = json!(&*crate::snapshot::budget::LIMITS);
    support
});

fn limit(field: &str) -> usize {
    NATIVE_SUPPORT["limits"][field]
        .as_u64()
        .expect("native runner limit") as usize
}

pub(crate) enum RepairDecision {
    Rebuild(String),
    Finish(Completion),
}

/// Only a live model proposal can open a draft for correction.
/// A child may correct bytes inside the replacements it just proposed.
pub(super) struct RepairGrant {
    patch: Option<DraftPatch>,
}

struct DraftPatch {
    base: String,
    goal: String,
    digest: String,
    spans: Vec<Range<usize>>,
}

impl RepairGrant {
    pub(super) fn root() -> Self {
        Self { patch: None }
    }

    pub(super) fn edit(
        base: &str,
        goal: &str,
        edit: &SourceEdit,
        original: &str,
        draft: &str,
    ) -> Option<Self> {
        if edit.path() != ENTRYPOINT {
            return None;
        }
        let mut spans = edit.replacement_ranges(original).ok()?;
        spans.retain(|span| !span.is_empty());
        Some(Self {
            patch: Some(DraftPatch {
                base: base.into(),
                goal: goal.into(),
                digest: hash(draft.as_bytes()),
                spans,
            }),
        })
    }
}

impl DraftPatch {
    fn corrected(
        &self,
        patch: &SourceEdit,
        draft: &str,
        corrected: &str,
        original: &str,
    ) -> Result<Self> {
        // Recheck against the API's grant even if the Worker already checked
        // the same ranges. A composed archive diff cannot grant more bytes.
        let spans = patch.corrected_ranges(draft, &self.spans)?;
        let mut goal = SourceGoal::read(&self.goal).ok_or_else(Error::missing)?;
        let edit = goal
            .edits
            .iter_mut()
            .find(|e| e.path() == ENTRYPOINT)
            .ok_or_else(Error::missing)?;
        if edit.apply(Some(original))? != draft || corrected == original {
            return Err(Error::missing());
        }
        *edit = super::review::compose(ENTRYPOINT, original, corrected)?;
        goal.validate()?;
        Ok(Self {
            base: self.base.clone(),
            goal: serde_json::to_string(&goal)?,
            digest: hash(corrected.as_bytes()),
            spans,
        })
    }
}

#[derive(Deserialize, Serialize, Clone, Copy)]
enum Phase {
    #[serde(rename = "author")]
    Author,
    #[serde(rename = "readback")]
    Readback,
}

#[derive(Deserialize, Serialize, Clone, Copy)]
enum Operation {
    #[serde(rename = "Part::Cut")]
    Cut,
    #[serde(rename = "Part::Common")]
    Common,
    #[serde(rename = "Part::Fuse")]
    Fuse,
    #[serde(rename = "Part::MultiCommon")]
    MultiCommon,
    #[serde(rename = "Part::MultiFuse")]
    MultiFuse,
}

#[derive(Deserialize, Serialize, Clone, Copy)]
enum Kind {
    AttributeError,
    TypeError,
    ValueError,
    SyntaxError,
    NameError,
    KernelError,
    RecomputeFailed,
    BooleanFailed,
    EmptySolid,
    InvalidSolid,
    ReadbackMismatch,
    InvalidEntrypoint,
    InvalidOutput,
    DuplicateOutput,
    InvalidPartName,
    UnsupportedFeature,
    ExpressionUnsupported,
    SharedDependency,
    InvalidDependency,
    MissingDriver,
    UnusedFeature,
    PartLimit,
    ObjectLimit,
    DocumentLimit,
}

/// An isolated runner cannot supply exception strings, labels, paths, source,
/// or free-form instructions. Indices are 1-based and never grant edit rights.
#[derive(Deserialize, Serialize, Clone, Copy)]
#[serde(deny_unknown_fields)]
pub(crate) struct DraftError {
    kind: Kind,
    phase: Phase,
    #[serde(skip_serializing_if = "Option::is_none")]
    line: Option<NonZeroUsize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    object: Option<NonZeroUsize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    part: Option<NonZeroUsize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    operation: Option<Operation>,
}

impl DraftError {
    fn description(self) -> String {
        let why = match self.kind {
            Kind::AttributeError => "对象属性不可用",
            Kind::TypeError => "参数类型不匹配",
            Kind::ValueError => "参数值无效",
            Kind::SyntaxError => "语法错误",
            Kind::NameError => "引用了未定义的名称",
            Kind::KernelError => "几何内核运算失败",
            Kind::RecomputeFailed => "特征重算失败",
            Kind::BooleanFailed => "布尔特征重算失败",
            Kind::EmptySolid => "没有生成实体",
            Kind::InvalidSolid => "工件未形成单个有效实体",
            Kind::ReadbackMismatch => "回读的实体与特征树不一致",
            Kind::InvalidEntrypoint => "缺少 make_model(doc) 建模函数",
            Kind::InvalidOutput => "需要返回文档中的最终特征对象",
            Kind::DuplicateOutput => "多件输出中重复返回了同一特征",
            Kind::InvalidPartName => "内部名称不符合多工件命名要求",
            Kind::UnsupportedFeature => "不属于当前支持的原生 Part 特征",
            Kind::ExpressionUnsupported => "使用了不支持的属性表达式",
            Kind::SharedDependency => "与先前工件共用了特征",
            Kind::InvalidDependency => "存在文档外的特征依赖",
            Kind::MissingDriver => "缺少可编辑的基础体长度参数",
            Kind::UnusedFeature => "未关联到任何输出工件",
            Kind::PartLimit => "输出工件数量超限",
            Kind::ObjectLimit => "文档对象数量超限",
            Kind::DocumentLimit => "原生文件超过回读限制",
        };
        let at = if let Some(line) = self.line {
            format!("model.py 第 {line} 行")
        } else if let Some(part) = self.part {
            format!("第 {part} 个输出工件")
        } else if let Some(object) = self.object {
            format!("文档第 {object} 个特征")
        } else {
            String::new()
        };
        format!("FreeCAD {at}{why}")
    }

    // A repair gets only the relevant rule. The full type list is opt-in.
    fn retry(self) -> Option<String> {
        Some(match self.kind {
            Kind::InvalidEntrypoint => "Define make_model(doc) in model.py.".into(),
            Kind::InvalidOutput => NATIVE_SUPPORT["returns"].as_str()?.into(),
            Kind::DuplicateOutput => "Return each final feature once. Do not return intermediate objects.".into(),
            Kind::InvalidPartName => format!(
                "Use distinct ASCII identifier Names up to {} characters, excluding model. Set Name at creation, not Label.",
                limit("part_name_chars")
            ),
            Kind::UnsupportedFeature => "Use native Part primitives and linked operations. No static shapes, Sketch, PartDesign or proxies. Call inspect_freecad for exact types.".into(),
            Kind::ExpressionUnsupported => "Set numeric properties in make_model(doc) without ExpressionEngine.".into(),
            Kind::SharedDependency => "An earlier output owns a dependency. Give each part independent features, including its own cutting tools.".into(),
            Kind::InvalidDependency => "Create every dependency in the supplied doc.".into(),
            Kind::MissingDriver => "Include a native primitive with an editable length in this part's tree.".into(),
            Kind::UnusedFeature => "Remove the unused feature or link it to exactly one output tree.".into(),
            Kind::PartLimit => format!("Return at most {} independent final features.", limit("parts")),
            Kind::ObjectLimit => format!("Use at most {} document objects including intermediate features.", limit("document_objects")),
            Kind::DocumentLimit => format!("Simplify the document. FCStd readback allows {} entries and {} uncompressed bytes.", limit("fcstd_entries"), limit("fcstd_uncompressed_bytes")),
            _ => return None,
        })
    }

    fn input(self, source: &str, context: &Value, patch: Option<&DraftPatch>) -> Result<Value> {
        let count = source.lines().count();
        if self.line.is_some_and(|n| n.get() > count)
            || self
                .object
                .is_some_and(|n| n.get() > limit("document_objects"))
            || self.part.is_some_and(|n| n.get() > limit("parts"))
        {
            return Err(Error::missing());
        }
        let mut input = context.clone();
        input["build_error"] = json!(self);
        input["build_error"]["ok"] = json!(false);
        if let Some(hint) = self.retry() {
            input["build_error"]["retry"] = json!(hint);
        }
        input["files"] = json!([ENTRYPOINT]);
        input["model_lines"] = json!(count);
        input["units"] = json!("mm");
        input["_change_limit"] = json!(MAX_REPLACEMENTS);
        // A failed boolean/recompute often has no Python frame. Don't guess a
        // line. Even a real frame is a location hint, not the repair scope.
        if let Some(line) = self.line.map(NonZeroUsize::get)
            && let Ok(Some(mut read)) = native_window(source, line, line, "", 0)
            && let Some(text) = read["lines"].as_str()
            && !text.trim().is_empty()
            && text.trim() != source.trim()
        {
            read["path"] = json!(ENTRYPOINT);
            input["read"] = read;
        }
        if let Some(edit) = patch {
            if let Some(intent) = SourceGoal::read(&edit.goal).and_then(|g| g.model_intent) {
                input["intent"] = json!(intent);
            }
            if edit.spans.is_empty() {
                input["edit_blocked"] = json!("No new bytes remain in this patch. Ask or explain.");
            } else {
                let line_at = |i: usize| {
                    source.as_bytes()[..i]
                        .iter()
                        .filter(|&&x| x == b'\n')
                        .count()
                        + 1
                };
                input["changed_lines"] = json!(
                    edit.spans
                        .iter()
                        .map(|s| { [line_at(s.start), line_at(s.end - 1)] })
                        .collect::<Vec<_>>()
                );
            }
        }
        Ok(input)
    }

    pub(crate) async fn repair(
        self,
        store: &std::sync::Arc<Store>,
        id: &str,
        rev: i64,
        job: &BuildJob,
        review: &mut ReviewGrant,
        scope: Option<&crate::project_runtime::Scope>,
    ) -> Result<RepairDecision> {
        let invalid = || Error::invalid("No applicable local FreeCAD correction");
        let selected = &review.selected;
        let RepairGrant { patch } = review.repair.as_mut().ok_or_else(invalid)?;
        let source = job.files.get(ENTRYPOINT).ok_or_else(invalid)?;
        let digest = hash(source.as_bytes());
        let frozen = |db: &rusqlite::Connection| -> Result<Value> {
            let row = store::fence(db, id, rev, true)?;
            let matches = match patch.as_ref() {
                Some(edit) => {
                    digest == edit.digest
                        && row["base_preview_id"] == edit.base
                        && row["goal"] == edit.goal
                        && row["checkpoint"].is_null()
                }
                None => {
                    row["base_preview_id"].is_null()
                        && row["checkpoint"]["engine"] == "freecad"
                        && row["checkpoint"]["model_py"] == *source
                }
            };
            if !matches || !authorized(db, id, &row) {
                return Err(Error::missing());
            }
            Ok(row)
        };
        let (row, input) = {
            let db = store.connection()?;
            let row = frozen(&db)?;
            let input = self.input(source, &review.context, patch.as_ref())?;
            let state = selected.config.lock().unwrap();
            state
                .as_ref()
                .filter(|c| c.version == selected.version)
                .ok_or_else(invalid)?;
            store::event(
                &db,
                row["session_id"].as_str().ok_or_else(invalid)?,
                id,
                None,
                "progress",
                json!({"input_revision":rev,"stage":"source_tool",
                    "message": format!("{}。本次草稿未通过构建，已将诊断交回模型。", self.description())}),
            )?;
            if let Some(line) = input["read"]["first_line"].as_u64() {
                progress(
                    &db,
                    &row,
                    &format!("读取失败草稿 {ENTRYPOINT} 第 {line} 行"),
                    SourceObservation::ReadSource {
                        path: ENTRYPOINT.into(),
                        first_line: line as usize,
                        last_line: line as usize,
                        sha256: digest.clone(),
                    },
                )?;
            }
            (row, input)
        };
        let live = Turn::begin(store, id, rev)?;
        let work = Work {
            task: Task::Repair {
                writable: patch.as_ref().map(|edit| edit.spans.clone()),
            },
            // No project tree, CAD query handle, fabricated geometry or picks.
            project: Some(Project {
                files: BTreeMap::from([(ENTRYPOINT.into(), source.clone())]),
                native_parameters: Some(json!({})),
                picks: Picks::from_geometry(
                    "",
                    &Value::Null,
                    &Value::Null,
                    std::iter::empty(),
                    vec![],
                )?,
                correction: None,
                revision: rev,
                identity: Value::Null,
            }),
            input,
        };
        let host = Host {
            store,
            row: &row,
            selected,
            live: &live,
            cad: None,
            candidate: None,
            work: &work,
            reads: Default::default(),
            inspections: Default::default(),
            measurements: Default::default(),
            permitted: Default::default(),
        };
        let edit = match host.execute(scope).await.map_err(|_| invalid())? {
            Outcome::Build {
                edit,
                target_pick: None,
                ..
            } if edit.path() == ENTRYPOINT => edit,
            Outcome::Ask(question, resume) => {
                // A later answer will use the archived parent (or last valid
                // draft). Never apply a failed read position to either.
                let resume = json!({"clarification":resume["clarification"], "pick_count":0});
                return Ok(RepairDecision::Finish(Completion {
                    result: Ok(Outcome::Ask(question, resume)),
                    measurements: vec![],
                }));
            }
            Outcome::Reply(reply) => {
                return Ok(RepairDecision::Finish(Completion {
                    result: Ok(Outcome::Reply(reply)),
                    measurements: vec![],
                }));
            }
            _ => return Err(invalid()),
        };
        validate_edit(&edit)?;
        let corrected = edit.apply(Some(source))?;
        if corrected.contains('\0')
            || job.files.values().map(String::len).sum::<usize>() - source.len() + corrected.len()
                > MAX_SOURCE_BYTES
        {
            return Err(invalid());
        }
        let mut db = store.connection()?;
        let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let row = frozen(&tx)?;
        let state = selected.config.lock().unwrap();
        if state.as_ref().is_none_or(|c| c.version != selected.version) {
            return Err(invalid());
        }
        let (target, next_patch) = if let Some(grant) = patch.as_ref() {
            let (commit, tree) =
                super::verified_tree(store.root(), &tx, &grant.base)?.ok_or_else(invalid)?;
            if commit
                != SourceGoal::read(&grant.goal)
                    .ok_or_else(invalid)?
                    .source_commit_id
            {
                return Err(invalid());
            }
            let original = tree
                .files
                .get("source/model.py")
                .and_then(|b| std::str::from_utf8(b).ok())
                .ok_or_else(invalid)?;
            let next = grant.corrected(&edit, source, &corrected, original)?;
            tx.execute(
                "UPDATE attempts SET goal=?1 WHERE id=?2",
                params![next.goal, id],
            )?;
            ("子版", Some(next))
        } else {
            let checkpoint =
                ManagedRoot::new(SourceEngine::Freecad, corrected.clone()).ok_or_else(invalid)?;
            tx.execute(
                "UPDATE attempts SET checkpoint=?1 WHERE id=?2",
                params![serde_json::to_string(&checkpoint)?, id],
            )?;
            ("首件", None)
        };
        progress(
            &tx,
            &row,
            &format!("已修正 {ENTRYPOINT} 的局部草稿，正在重新构建{target}。"),
            SourceObservation::PatchSource {
                path: ENTRYPOINT.into(),
                sha256: hash(corrected.as_bytes()),
            },
        )?;
        tx.commit()?;
        *patch = next_patch;
        Ok(RepairDecision::Rebuild(corrected))
    }
}

impl ReviewGrant {
    /// No valid draft is available. Suspend on the user's original target
    /// or record the explanation without publishing a model.
    pub(crate) fn finish_failed(&self, store: &Store, done: Completion) -> Result<()> {
        let id = &self.binding.attempt_id;
        let sid = &self.binding.session_id;
        let rev = self.binding.revision;
        let mut db = store.connection()?;
        let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let row = store::fence(&tx, id, rev, true)?;
        let state = self.selected.config.lock().unwrap();
        let config = state
            .as_ref()
            .filter(|c| c.version == self.selected.version)
            .ok_or_else(Error::missing)?;
        if !authorized(&tx, id, &row) || !self.can_repair() {
            return Err(Error::missing());
        }
        if row["base_preview_id"].is_null() {
            // Remove only the live failed generated root. An imported file
            // never has a repair grant. The question replaces it atomically.
            if row["checkpoint"]["engine"] != "freecad" || ManagedRoot::for_attempt(&row).is_none()
            {
                return Err(Error::missing());
            }
            tx.execute("UPDATE attempts SET checkpoint=NULL WHERE id=?1", [id])?;
        }
        match done.result {
            Ok(Outcome::Ask(question, mut resume)) => {
                resume["pick_count"] = json!(
                    self.context["parent"]["picks"]
                        .as_array()
                        .map_or(0, Vec::len)
                );
                if let Some(redo) = self.context.get("redo") {
                    resume["redo"] = redo.clone();
                }
                let checkpoint = json!({"schema":crate::contract::CLARIFICATION_SCHEMA,
                    "question":question,"message_id":self.binding.message_id,"provider_tool":"ask",
                    "need":crate::contract::ClarificationNeed::SourceQuestion});
                crate::message_source::pause_for_answer(&tx, &row, checkpoint)?;
                config.suspend(&tx, &self.binding, resume)?;
            }
            Ok(Outcome::Reply(text)) if !text.trim().is_empty() => {
                let event = store::event(
                    &tx,
                    sid,
                    id,
                    None,
                    "progress",
                    json!({"input_revision":rev,"stage":"model_reply",
                        "message":format!("{}{text}", super::super::history::REPLY_PREFIX)}),
                )?;
                tx.execute(
                    "UPDATE model_turns SET reply_event_id=?1 WHERE attempt_id=?2",
                    params![event["id"].as_i64().ok_or_else(Error::missing)?, id],
                )?;
                store::finish_attempt(&tx, id, sid, "completed")?;
            }
            _ => return Err(Error::missing()),
        }
        tx.commit()?;
        Ok(())
    }
}

pub(crate) fn repair_failed(
    store: &Store,
    id: &str,
    rev: i64,
    fault: Option<DraftError>,
) -> Result<()> {
    let mut db = store.connection()?;
    let tx = db.transaction()?;
    let row = store::fence(&tx, id, rev, true)?;
    let detail = fault
        .map(DraftError::description)
        .unwrap_or_else(|| "FreeCAD 未能构建修正后的草稿".into());
    let next = if row["base_preview_id"].is_null() {
        "请在本会话重新发送零件要求，写明关键尺寸和特征。"
    } else {
        "原版未改动。请在原版上补充要修改的特征和目标尺寸。"
    };
    store::event(
        &tx,
        row["session_id"].as_str().unwrap(),
        id,
        None,
        "progress",
        json!({"input_revision":rev,"stage":"model_reply",
               "message":format!("{detail}。未生成版本，已停止自动修正。{next}")}),
    )?;
    tx.commit()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::source_edit::Replacement;

    #[test]
    fn empty_solid_is_not_a_source_line_and_no_runner_text_crosses_the_boundary() {
        let mut frame =
            json!({"kind":"EmptySolid","part":1,"operation":"Part::Common","phase":"author"});
        let fault: DraftError = serde_json::from_value(frame.clone()).unwrap();
        let context = json!({"text":"保留交集"});
        let input = fault.input("private source", &context, None).unwrap();
        assert_eq!(input["build_error"]["kind"], "EmptySolid");
        assert!(input.get("read").is_none() && !input.to_string().contains("private source"));
        frame["message"] = json!("raw exception");
        assert!(serde_json::from_value::<DraftError>(frame).is_err());
        assert!(
            serde_json::from_value::<DraftError>(json!({"kind":"Timeout","phase":"readback"}))
                .is_err()
        );

        let line = "x".repeat(500);
        let error: DraftError =
            serde_json::from_value(json!({"kind":"SyntaxError","phase":"author","line":2}))
                .unwrap();
        let input = error
            .input(&format!("first\n{line}\n{line}"), &context, None)
            .unwrap();
        assert_eq!(input["read"]["lines"], line);
    }

    #[test]
    fn native_diagnostic_is_bounded_and_the_full_contract_is_opt_in() {
        let frame = json!({"kind":"UnsupportedFeature","object":1,"phase":"author"});
        let fault: DraftError = serde_json::from_value(frame.clone()).unwrap();
        let input = fault.input("private source", &json!({}), None).unwrap();
        let error = &input["build_error"];
        assert_eq!(error["object"], 1);
        assert!(error["retry"].as_str().unwrap().contains("inspect_freecad"));
        assert!(!input.to_string().contains("Part::Box"));
        assert!(
            NATIVE_SUPPORT["primitives"]
                .as_array()
                .unwrap()
                .contains(&json!("Part::Box"))
        );
        let mut bad = frame.clone();
        bad["name"] = json!("untrusted label");
        assert!(serde_json::from_value::<DraftError>(bad).is_err());
        let mut outside = frame;
        outside["object"] = json!(limit("document_objects") + 1);
        let invalid: DraftError = serde_json::from_value(outside).unwrap();
        assert!(invalid.input("", &json!({}), None).is_err());
    }

    #[test]
    fn repairs_can_span_lines_without_gaining_write_access_to_their_quotes() {
        let draft = "head\nlength = bad\nmiddle\nradius = wrong\nend";
        let spans = vec![
            draft.find("wrong").unwrap()..draft.find("\nend").unwrap(),
            draft.find("bad").unwrap()..draft.find("\nmiddle").unwrap(),
        ];
        let patch = SourceEdit::ReplaceMany {
            path: ENTRYPOINT.into(),
            changes: vec![
                Replacement {
                    before: "radius = wrong".into(),
                    after: "radius = 2".into(),
                },
                Replacement {
                    before: "length = bad\nmiddle".into(),
                    after: "length = (\n    12\n)\nmiddle".into(),
                },
            ],
        };
        let next = patch.corrected_ranges(draft, &spans).unwrap();
        let corrected = patch.apply(Some(draft)).unwrap();
        assert_eq!(&corrected[next[0].clone()], "2");
        assert_eq!(&corrected[next[1].clone()], "(\n    12\n)");
        let leak = SourceEdit::Replace {
            path: ENTRYPOINT.into(),
            before: "12\n)\nmiddle".into(),
            after: "8\n)\nother".into(),
        };
        assert!(leak.corrected_ranges(&corrected, &next).is_err());
    }
}
