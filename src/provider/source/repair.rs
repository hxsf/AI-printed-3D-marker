//! One local repair of a generated FreeCAD root. No runner text crosses the
//! provider boundary: the API takes the failing line from its own checkpoint.
use super::{Host, Outcome, Patch, Selection, Task, Turn, Work, authorized, progress};
use crate::{
    snapshot::hash,
    source_edit::{SourceEdit, SourceObservation, validate_edit},
    source_project::{ENTRYPOINT, ManagedRoot, SourceEngine},
    store::{self, Error, Result, Store},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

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
        source: &str,
        selected: Selection,
        scope: Option<&crate::project_runtime::Scope>,
    ) -> Result<String> {
        const MAX_LINE: usize = 384;
        let invalid = || Error::invalid("No applicable local FreeCAD correction");
        let line = source
            .lines()
            .nth(self.line.checked_sub(1).ok_or_else(invalid)?)
            .filter(|line| {
                !line.trim().is_empty() && line.len() <= MAX_LINE && source.trim() != line.trim()
            })
            .ok_or_else(invalid)?;
        let frozen = |db: &rusqlite::Connection| -> Result<Value> {
            let row = store::fence(db, id, rev, true)?;
            if !row["base_preview_id"].is_null()
                || row["checkpoint"]["engine"] != "freecad"
                || row["checkpoint"]["model_py"] != source
                || !authorized(db, id, &row)
            {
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
                    sha256: hash(source.as_bytes()),
                },
            )?;
            row
        };
        let live = Turn::begin(store, id, rev)?;
        let work = Work {
            task: Task::Repair,
            project: None,
            input: json!({"build_error":self,
            "read":{"path":ENTRYPOINT,"first_line":self.line,"lines":line}}),
        };
        let host = Host {
            store,
            row: &row,
            selected: &selected,
            live: &live,
            cad: None,
            work: &work,
        };
        let Outcome::Repair(arguments) = host.execute(scope).await.map_err(|_| invalid())? else {
            return Err(invalid());
        };
        let Patch { before, after } = serde_json::from_str(&arguments).map_err(|_| invalid())?;
        if before != line
            || after.trim().is_empty()
            || after.len() > MAX_LINE
            || after.contains(['\r', '\n'])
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
        if corrected.len() > ManagedRoot::MAX_GENERATED_BYTES {
            return Err(invalid());
        }
        let checkpoint =
            ManagedRoot::new(SourceEngine::Freecad, corrected.clone()).ok_or_else(invalid)?;
        let mut db = store.connection()?;
        let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let row = frozen(&tx)?;
        let state = selected.config.lock().unwrap();
        if state.as_ref().is_none_or(|c| c.version != selected.version) {
            return Err(invalid());
        }
        tx.execute(
            "UPDATE attempts SET checkpoint=?1 WHERE id=?2",
            rusqlite::params![serde_json::to_string(&checkpoint)?, id],
        )?;
        progress(
            &tx,
            &row,
            &format!("已替换草稿第 {} 行，正在重新构建首件。", self.line),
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
    store::event(
        &tx,
        row["session_id"].as_str().unwrap(),
        id,
        None,
        "progress",
        json!({"input_revision":rev,"stage":"model_reply",
               "message":format!("{detail}。未生成版本，已停止自动修正。请在本会话重新发送零件要求，写明关键尺寸和特征。")}),
    )?;
    tx.commit()?;
    Ok(())
}
