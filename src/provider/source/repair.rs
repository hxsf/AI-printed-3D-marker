//! One correction of an API-verified FreeCAD draft. The runner sends only a
//! typed fault. The API extracts a line from the exact bytes it built.
use super::{Host, Outcome, Patch, Selection, Task, Turn, Work, authorized, progress};
use crate::{
    snapshot::hash,
    source_edit::{
        BuildJob, MAX_SOURCE_BYTES, Replacement, SourceEdit, SourceGoal, SourceObservation,
        unique_fragment, validate_edit,
    },
    source_project::{ENTRYPOINT, ManagedRoot, SourceEngine},
    store::{self, Error, Result, Store},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::ops::Range;

/// Only the current model invocation can issue this single-use grant.
/// A child may correct bytes inside the replacement it just proposed.
pub(crate) struct RepairGrant {
    selected: Selection,
    patch: Option<DraftPatch>,
}

struct DraftPatch {
    base: String,
    goal: String,
    digest: String,
    spans: Vec<Range<usize>>,
}

impl RepairGrant {
    pub(super) fn root(selected: Selection) -> Self {
        Self {
            selected,
            patch: None,
        }
    }

    pub(super) fn edit(
        selected: &Selection,
        base: &str,
        goal: &str,
        edit: &SourceEdit,
        original: &str,
        draft: &str,
    ) -> Option<Self> {
        if edit.path() != ENTRYPOINT
            || !matches!(
                edit,
                SourceEdit::Replace { .. } | SourceEdit::ReplaceMany { .. }
            )
        {
            return None;
        }
        // Offsets refer to the built draft, in the submitted change order.
        let spans = edit.replacement_ranges(original).ok()?;
        if spans.iter().all(|span| span.is_empty()) {
            return None;
        }
        Some(Self {
            selected: selected.clone(),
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
    // Never give the model a line that implicates two replacements. Deletions
    // have no surviving bytes to authorize, even inside the reported line.
    fn owner(&self, line: Range<usize>) -> Option<usize> {
        let mut hits =
            self.spans.iter().enumerate().filter(|(_, span)| {
                !span.is_empty() && line.start < span.end && line.end > span.start
            });
        let (index, _) = hits.next()?;
        hits.next().is_none().then_some(index)
    }

    // The prefix and suffix cover every other change, including those on
    // either side of a partial-line replacement. Keep the frozen parent goal.
    fn corrected_goal(&self, index: usize, draft: &str, corrected: &str) -> Result<String> {
        let span = &self.spans[index];
        let replacement = corrected
            .strip_prefix(&draft[..span.start])
            .and_then(|s| s.strip_suffix(&draft[span.end..]))
            .ok_or_else(Error::missing)?;
        let mut goal = SourceGoal::read(&self.goal).ok_or_else(Error::missing)?;
        let after = match goal.edits.as_mut_slice() {
            [SourceEdit::Replace { after, .. }] if index == 0 => after,
            [SourceEdit::ReplaceMany { changes, .. }] => {
                &mut changes.get_mut(index).ok_or_else(Error::missing)?.after
            }
            _ => return Err(Error::missing()),
        };
        if draft.get(span.clone()) != Some(after.as_str()) {
            return Err(Error::missing());
        }
        *after = replacement.into();
        goal.validate()?;
        Ok(serde_json::to_string(&goal)?)
    }
}

#[derive(Deserialize, Serialize, Clone, Copy)]
enum Kind {
    #[serde(rename = "AttributeError")]
    Attribute,
    #[serde(rename = "TypeError")]
    Type,
    #[serde(rename = "ValueError")]
    Value,
    #[serde(rename = "NameError")]
    Name,
}

#[derive(Deserialize, Serialize, Clone, Copy)]
#[serde(deny_unknown_fields)]
pub(crate) struct DraftError {
    line: usize,
    kind: Kind,
}

impl DraftError {
    fn description(self) -> String {
        let why = match self.kind {
            Kind::Attribute => "对象属性不可用",
            Kind::Type => "参数类型不匹配",
            Kind::Value => "参数值无效",
            Kind::Name => "引用了未定义的名称",
        };
        format!("FreeCAD 在 model.py 第 {} 行遇到错误（{why}）", self.line)
    }

    pub(crate) async fn repair(
        self,
        store: &std::sync::Arc<Store>,
        id: &str,
        rev: i64,
        job: &BuildJob,
        grant: RepairGrant,
        scope: Option<&crate::project_runtime::Scope>,
    ) -> Result<String> {
        const MAX_LINE: usize = 384;
        let invalid = || Error::invalid("No applicable local FreeCAD correction");
        let RepairGrant { selected, patch } = grant;
        let source = job.files.get(ENTRYPOINT).ok_or_else(invalid)?;
        let digest = hash(source.as_bytes());
        let line = source
            .lines()
            .nth(self.line.checked_sub(1).ok_or_else(invalid)?)
            .filter(|line| {
                !line.trim().is_empty()
                    && line.len() <= MAX_LINE
                    && source.trim() != line.trim()
                    && unique_fragment(source, line)
            })
            .ok_or_else(invalid)?;
        let target_patch = if let Some(edit) = &patch {
            if digest != edit.digest {
                return Err(invalid());
            }
            let start = source.find(line).ok_or_else(invalid)?;
            let index = edit.owner(start..start + line.len()).ok_or_else(invalid)?;
            Some((edit, index))
        } else {
            None
        };
        let frozen = |db: &rusqlite::Connection| -> Result<Value> {
            let row = store::fence(db, id, rev, true)?;
            let matches = match &patch {
                Some(edit) => {
                    row["base_preview_id"] == edit.base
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
        let row = {
            let db = store.connection()?;
            let row = frozen(&db)?;
            let state = selected.config.lock().unwrap();
            state
                .as_ref()
                .filter(|c| c.version == selected.version)
                .ok_or_else(invalid)?;
            progress(
                &db,
                &row,
                &format!("{}，正在尝试一次局部修正。", self.description()),
                SourceObservation::ReadSource {
                    path: ENTRYPOINT.into(),
                    first_line: self.line,
                    last_line: self.line,
                    sha256: digest,
                },
            )?;
            row
        };
        let live = Turn::begin(store, id, rev)?;
        let mut input = json!({"build_error":self, "calls_after_this":0,
            "read":{"path":ENTRYPOINT,"first_line":self.line,"lines":line}});
        if let Some(edit) = &patch
            && let Some(intent) = SourceGoal::read(&edit.goal).and_then(|goal| goal.model_intent)
        {
            input["intent"] = json!(intent);
        }
        let work = Work {
            task: Task::Repair,
            project: None,
            input,
        };
        let host = Host {
            store,
            row: &row,
            selected: &selected,
            live: &live,
            cad: None,
            candidate: None,
            work: &work,
            measurements: Default::default(),
            permits: Default::default(),
        };
        let Outcome::Repair(arguments) = host.execute(scope).await.map_err(|_| invalid())? else {
            return Err(invalid());
        };
        let Patch { changes } = serde_json::from_str(&arguments).map_err(|_| invalid())?;
        let [Replacement { before, after }]: [Replacement; 1] =
            changes.try_into().map_err(|_| invalid())?;
        if before != line
            || after.trim().is_empty()
            || after.len() > MAX_LINE
            || after.contains(['\r', '\n', '\0'])
        {
            return Err(invalid());
        }
        let edit = SourceEdit::Replace {
            path: ENTRYPOINT.into(),
            before,
            after,
        };
        validate_edit(&edit)?;
        let corrected = edit.apply(Some(source))?;
        if job.files.values().map(String::len).sum::<usize>() - source.len() + corrected.len()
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
        let target = if let Some((edit, index)) = target_patch {
            let goal = edit.corrected_goal(index, source, &corrected)?;
            tx.execute(
                "UPDATE attempts SET goal=?1 WHERE id=?2",
                rusqlite::params![goal, id],
            )?;
            "子版"
        } else {
            if corrected.len() > ManagedRoot::MAX_GENERATED_BYTES {
                return Err(invalid());
            }
            let checkpoint =
                ManagedRoot::new(SourceEngine::Freecad, corrected.clone()).ok_or_else(invalid)?;
            tx.execute(
                "UPDATE attempts SET checkpoint=?1 WHERE id=?2",
                rusqlite::params![serde_json::to_string(&checkpoint)?, id],
            )?;
            "首件"
        };
        progress(
            &tx,
            &row,
            &format!("已替换草稿第 {} 行，正在重新构建{target}。", self.line),
            SourceObservation::PatchSource {
                path: ENTRYPOINT.into(),
                sha256: hash(corrected.as_bytes()),
            },
        )?;
        tx.commit()?;
        Ok(corrected)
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
