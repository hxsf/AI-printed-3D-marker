//! API-owned replay state for source dialogues. The old workspace is disposable.
use crate::{
    snapshot::hash,
    source_edit::{SourceEdit, SourceGoal, SourceMeshing, SourceObservation, validate_edit},
    source_git::verified_tree,
    store::{Error, Result, Store, event},
};
use rusqlite::Connection;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeMap;

pub const SOURCE_PATCH_SCHEMA: &str = "cad-source-patch/v1";
pub const SOURCE_CHECKPOINT_SCHEMA: &str = "cad-source-dialogue-checkpoint/v1";
pub const MAX_SOURCE_TURNS: usize = 12;
pub(crate) const MAX_SOURCE_BYTES: usize = 512 * 1024;

#[derive(Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SourceCursor {
    pub next: usize,
    pub turns: usize,
}

#[derive(Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AcceptedPatch {
    pub edit: SourceEdit,
    pub sha256: String,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SourcePatchRequest {
    pub schema: String,
    pub expected_patches: usize,
    pub patch: AcceptedPatch,
    pub cursor: SourceCursor,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SourceCheckpoint {
    pub schema: String,
    pub base_preview_id: String,
    pub source_commit_id: String,
    pub patches: Vec<AcceptedPatch>,
    pub files: BTreeMap<String, String>,
    pub cursor: SourceCursor,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub meshing: Option<SourceMeshing>,
}

impl SourceCheckpoint {
    pub fn bind(&self, base: &str, goal: &SourceGoal) -> Result<()> {
        if self.schema != SOURCE_CHECKPOINT_SCHEMA
            || self.base_preview_id != base
            || self.source_commit_id != goal.source_commit_id
            || self.meshing != goal.meshing()
            || self.patches.is_empty()
        {
            return Err(Error::invalid(
                "Source checkpoint does not match the accepted source and meshing",
            ));
        }
        Ok(())
    }
}

impl Store {
    // Called with the checkpoint endpoint's revision fence and immediate transaction.
    pub(crate) fn accept_source_patch(
        &self,
        tx: &Connection,
        attempt: &Value,
        goal: &SourceGoal,
        input: SourcePatchRequest,
    ) -> Result<()> {
        let conflict = || {
            Error::new(
                409,
                "source_checkpoint_conflict",
                "Source patch is out of sequence",
            )
        };
        let base = attempt["base_preview_id"]
            .as_str()
            .ok_or_else(Error::missing)?;
        let mut saved = if attempt["checkpoint"].is_null() {
            SourceCheckpoint {
                schema: SOURCE_CHECKPOINT_SCHEMA.into(),
                base_preview_id: base.into(),
                source_commit_id: goal.source_commit_id.clone(),
                patches: Vec::new(),
                files: BTreeMap::new(),
                cursor: SourceCursor { next: 0, turns: 0 },
                meshing: goal.meshing(),
            }
        } else {
            let saved: SourceCheckpoint = serde_json::from_value(attempt["checkpoint"].clone())?;
            saved.bind(base, goal)?;
            saved
        };
        if input.expected_patches.checked_add(1) == Some(saved.patches.len())
            && saved.cursor == input.cursor
            && saved.patches.last() == Some(&input.patch)
        {
            return Ok(());
        }
        if input.expected_patches != saved.patches.len()
            || input.cursor.next <= saved.cursor.next
            || input.cursor.next > MAX_SOURCE_TURNS
            || input.cursor.turns <= saved.cursor.turns
            || input.cursor.turns >= MAX_SOURCE_TURNS
        {
            return Err(conflict());
        }
        let edit = &input.patch.edit;
        validate_edit(edit)?;
        let SourceEdit::Replace {
            path,
            before,
            after,
        } = edit
        else {
            return Err(Error::invalid(
                "Source dialogue can only checkpoint replacement patches",
            ));
        };
        if before.len() > 12 * 1024 || after.len() > 12 * 1024 {
            return Err(Error::invalid(
                "Source patch exceeds the local excerpt limit",
            ));
        }
        let archived;
        let current = match saved.files.get(path) {
            Some(current) => current.as_str(),
            None => {
                let (commit, source) = verified_tree(self.root(), tx, base)?
                    .ok_or_else(|| Error::invalid("Missing frozen source base"))?;
                if commit != goal.source_commit_id {
                    return Err(Error::invalid(
                        "Source commit differs from the accepted base",
                    ));
                }
                archived = source.files;
                let bytes = archived.get(&format!("source/{path}")).ok_or_else(|| {
                    Error::invalid("Source patch path is absent from the pinned commit")
                })?;
                std::str::from_utf8(bytes).map_err(|e| Error::internal(e.to_string()))?
            }
        };
        let changed = edit.apply(Some(current))?;
        if hash(changed.as_bytes()) != input.patch.sha256 {
            return Err(Error::invalid(
                "Agent patch digest does not match the accepted source",
            ));
        }
        let observation = SourceObservation::PatchSource {
            path: path.clone(),
            sha256: input.patch.sha256.clone(),
        };
        saved.files.insert(path.clone(), changed);
        if saved.files.values().map(String::len).sum::<usize>() > MAX_SOURCE_BYTES {
            return Err(Error::invalid(
                "Changed source files exceed the local workflow size limit",
            ));
        }
        saved.patches.push(input.patch);
        saved.cursor = input.cursor;
        let aid = attempt["id"].as_str().unwrap();
        tx.execute(
            "UPDATE attempts SET checkpoint=?1 WHERE id=?2",
            rusqlite::params![serde_json::to_string(&saved)?, aid],
        )?;
        let mut payload = json!({
            "input_revision": attempt["input_revision"],
            "stage": "source_tool", "message": "已提交源码补丁和恢复断点。",
            "source_tool": observation, "accepted_patches": saved.patches.len(),
        });
        if let Some(meshing) = saved.meshing {
            payload["meshing"] = json!(meshing);
        }
        event(
            tx,
            attempt["session_id"].as_str().unwrap(),
            aid,
            None,
            "checkpoint",
            payload,
        )?;
        Ok(())
    }
}
