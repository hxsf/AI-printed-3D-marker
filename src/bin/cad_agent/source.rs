//! Version-bound source tools shared by direct edits and the local dialogue loop.
use super::{Result, RunContext, fs, report_preview};
use marker_m1::{
    source_checkpoint::SourceCheckpoint,
    source_edit::{SourceEdit, SourceGoal, validate_edit, validate_source_path},
};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{collections::BTreeMap, path::PathBuf, time::Duration};

#[derive(Deserialize)]
pub(super) struct SourceFile {
    pub name: String,
    pub byte_length: u64,
    pub sha256: String,
}

pub(super) struct SourceWorkspace<'a, 'ctx> {
    ctx: &'a RunContext<'ctx>,
    directory: PathBuf,
    pub inventory: Vec<SourceFile>,
    pub edited: BTreeMap<String, String>,
}

impl<'a, 'ctx> SourceWorkspace<'a, 'ctx> {
    pub fn open(ctx: &'a RunContext<'ctx>, commit: &str) -> Result<Self> {
        let version: Value = ctx
            .api
            .get(&format!("{}/source-version", ctx.base_path))?
            .json()?;
        if version["preview_id"] != ctx.base_id || version["source"]["source_commit_id"] != commit {
            return Err("Source inventory does not bind the requested commit".into());
        }
        let directory = ctx.workspace.join("source-edits");
        fs::create_dir(&directory)?;
        Ok(Self {
            ctx,
            directory,
            inventory: serde_json::from_value(version["source"]["files"].clone())?,
            edited: BTreeMap::new(),
        })
    }

    fn file(&self, name: &str) -> Option<&SourceFile> {
        let archived = format!("source/{name}");
        self.inventory.iter().find(|file| file.name == archived)
    }

    pub fn read(&self, name: &str) -> Result<String> {
        if self.edited.contains_key(name) {
            return Ok(fs::read_to_string(self.directory.join(name))?);
        }
        let file = self
            .file(name)
            .ok_or("Source file is not in the selected Git inventory")?;
        let bytes = self
            .ctx
            .api
            .get(&format!("{}/artifacts/{}", self.ctx.base_path, file.name))?
            .bytes()?;
        if file.byte_length != bytes.len() as u64
            || file.sha256 != format!("{:x}", Sha256::digest(&bytes))
        {
            return Err("Archived source does not match the Git inventory".into());
        }
        Ok(String::from_utf8(bytes.to_vec())?)
    }

    pub fn apply(&mut self, edit: &SourceEdit) -> Result<&str> {
        validate_edit(edit).map_err(|error| error.message)?;
        let name = edit.path();
        let original = match edit {
            SourceEdit::Replace { .. } => Some(self.read(name)?),
            SourceEdit::Create { .. }
                if self.file(name).is_none() && !self.edited.contains_key(name) =>
            {
                None
            }
            SourceEdit::Create { .. } => return Err("Source file already exists".into()),
        };
        let edited = edit
            .apply(original.as_deref())
            .map_err(|error| error.message)?;
        self.write(name, edited)?;
        Ok(self.edited[name].as_str())
    }

    fn write(&mut self, name: &str, content: String) -> Result<()> {
        let destination = self.directory.join(name);
        fs::create_dir_all(destination.parent().ok_or("Source path has no parent")?)?;
        fs::write(&destination, content)?;
        self.edited
            .insert(name.into(), fs::read_to_string(destination)?);
        Ok(())
    }

    pub fn restore(&mut self, saved: &SourceCheckpoint) -> Result<()> {
        for (name, content) in &saved.files {
            validate_source_path(name).map_err(|error| error.message)?;
            let last = saved
                .patches
                .iter()
                .rev()
                .find(|patch| patch.edit.path() == name)
                .ok_or("Checkpoint file has no accepted patch")?;
            if last.sha256 != format!("{:x}", Sha256::digest(content.as_bytes())) {
                return Err("Checkpoint file does not match the accepted digest".into());
            }
            self.write(name, content.clone())?;
        }
        Ok(())
    }

    pub fn build(&self, dialogue: bool) -> Result<Option<Value>> {
        let ctx = self.ctx;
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
            .json(&json!({"input_revision": ctx.revision, "files": self.edited}))
            .send()?;
        report_preview(
            response,
            if dialogue {
                "source_dialogue"
            } else {
                "versioned_source"
            },
        )
    }
}

pub(super) fn run(
    ctx: &RunContext<'_>,
    goal: SourceGoal,
    checkpoint: Option<Value>,
) -> Result<bool> {
    goal.validate().map_err(|error| error.message)?;
    if let Some(text) = goal.text.as_deref() {
        let saved: Option<SourceCheckpoint> = checkpoint.map(serde_json::from_value).transpose()?;
        let mut decide = super::source_policy::Offline::new(text);
        if let Some(saved) = &saved {
            saved.bind(ctx.base_id, &goal).map_err(|e| e.message)?;
            decide.restore(saved.cursor.next)?;
        }
        return super::source_loop::run(ctx, &goal.source_commit_id, saved, |observation| {
            decide.next(observation)
        });
    }
    let mut source = SourceWorkspace::open(ctx, &goal.source_commit_id)?;
    for edit in &goal.edits {
        source.apply(edit)?;
    }
    let compact = goal.meshing().is_some();
    if compact {
        super::gate(ctx.pause_after, "source-patch")?;
    }
    let archived = source.build(false)?.is_some();
    if compact && !archived {
        ctx.api
            .post(
                &format!("{}/finish", ctx.attempt_path),
                json!({"input_revision": ctx.revision, "outcome": "failed"}),
            )?
            .error_for_status()?;
    }
    Ok(archived)
}
