//! Read only the selected files and send their bounded workspace edits to the CAD broker.
use super::{Result, RunContext, fs, report_preview};
use marker_m1::source_edit::{SourceEdit, SourceGoal};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{collections::BTreeMap, time::Duration};

pub(super) fn run(ctx: &RunContext<'_>, goal: SourceGoal) -> Result<bool> {
    goal.validate().map_err(|e| e.message)?;
    let version: Value = ctx
        .api
        .get(&format!("{}/source-version", ctx.base_path))?
        .json()?;
    let source = &version["source"];
    if version["preview_id"] != ctx.base_id || source["source_commit_id"] != goal.source_commit_id {
        return Err("Source inventory does not bind the requested commit".into());
    }
    let inventory = source["files"]
        .as_array()
        .ok_or("Missing source inventory")?;
    let work = ctx.workspace.join("source-edits");
    fs::create_dir(&work)?;
    let mut files = BTreeMap::new();
    for edit in &goal.edits {
        let name = edit.path();
        let archived_path = format!("source/{name}");
        let file = inventory.iter().find(|item| item["name"] == archived_path);
        let original = match (edit, file) {
            (SourceEdit::Create { .. }, None) => None,
            (SourceEdit::Replace { .. }, Some(file)) => {
                let bytes = ctx
                    .api
                    .get(&format!("{}/artifacts/{archived_path}", ctx.base_path))?
                    .bytes()?;
                if file["byte_length"].as_u64() != Some(bytes.len() as u64)
                    || file["sha256"] != format!("{:x}", Sha256::digest(&bytes))
                {
                    return Err("Archived source does not match the Git inventory".into());
                }
                Some(String::from_utf8(bytes.to_vec())?)
            }
            _ => {
                return Err(
                    "Source edit conflicts with the selected commit's file inventory".into(),
                );
            }
        };
        let edited = edit.apply(original.as_deref()).map_err(|e| e.message)?;
        let destination = work.join(name);
        fs::create_dir_all(destination.parent().ok_or("Source path has no parent")?)?;
        fs::write(&destination, edited)?;
        files.insert(name, fs::read_to_string(destination)?);
    }
    ctx.api
        .post(
            &format!("{}/events", ctx.attempt_path),
            json!({
                "input_revision": ctx.revision, "stage": "cad_build",
                "message": "已读取选定版本并应用源码变更，正在隔离环境重算 CAD。",
            }),
        )?
        .error_for_status()?;
    let response = ctx
        .api
        .client
        .post(format!("{}{}/build-source", ctx.api.url, ctx.attempt_path))
        .timeout(Duration::from_secs(150))
        .json(&json!({"input_revision": ctx.revision, "files": files}))
        .send()?;
    Ok(report_preview(response, "versioned_source")?.is_some())
}
