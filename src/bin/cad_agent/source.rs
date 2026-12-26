//! Version-bound source tools shared by direct edits and the local dialogue loop.
use super::{Api, Result, RunContext, fs, report_preview};
use marker_m1::{
    operation_trace::{StageClock, ToolName, ToolStatus},
    source_checkpoint::SourceCheckpoint,
    source_edit::{SourceEdit, SourceGoal, SourceObservation, validate_edit, validate_source_path},
    source_project::ProjectGoal,
};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    path::{Path, PathBuf},
    time::Duration,
};

#[derive(Deserialize)]
pub(super) struct SourceFile {
    pub name: String,
    pub byte_length: u64,
    pub sha256: String,
}

pub(super) struct SourceWorkspace<'a> {
    api: &'a Api,
    attempt_path: &'a str,
    revision: i64,
    base_path: Option<&'a str>,
    directory: PathBuf,
    pub inventory: Vec<SourceFile>,
    pub edited: BTreeMap<String, String>,
}

impl<'a> SourceWorkspace<'a> {
    fn empty(api: &'a Api, attempt_path: &'a str, revision: i64, workspace: &Path) -> Result<Self> {
        let directory = workspace.join("source-edits");
        fs::create_dir(&directory)?;
        Ok(Self {
            api,
            attempt_path,
            revision,
            base_path: None,
            directory,
            inventory: Vec::new(),
            edited: BTreeMap::new(),
        })
    }

    pub fn open(ctx: &RunContext<'a>, commit: &str) -> Result<Self> {
        let version: Value = ctx
            .api
            .get(&format!("{}/source-version", ctx.base_path))?
            .json()?;
        if version["preview_id"] != ctx.base_id || version["source"]["source_commit_id"] != commit {
            return Err("Source inventory does not bind the requested commit".into());
        }
        let mut workspace = Self::empty(ctx.api, ctx.attempt_path, ctx.revision, &ctx.workspace)?;
        workspace.base_path = Some(ctx.base_path);
        workspace.inventory = serde_json::from_value(version["source"]["files"].clone())?;
        Ok(workspace)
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
        let base = self
            .base_path
            .ok_or("Initial project has no archived base")?;
        let bytes = self
            .api
            .get(&format!("{base}/artifacts/{}", file.name))?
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

    pub fn build(&self, plan_source: &str) -> Result<Option<Value>> {
        let clock = StageClock::start();
        let timing = clock.tool(ToolName::BuildSource, ToolStatus::Started);
        let tool_call_id = timing.call_id.clone();
        let message = if self.base_path.is_some() {
            "已读取选定版本并应用源码变更，正在隔离环境重算 CAD。"
        } else {
            "已创建第一份项目源码，正在隔离环境生成 CAD。"
        };
        self.api
            .post(
                &format!("{}/events", self.attempt_path),
                json!({
                    "input_revision": self.revision, "stage": "cad_build", "message": message,
                    "tool_timing": timing,
                }),
            )?
            .error_for_status()?;
        let response = self
            .api
            .client
            .post(format!(
                "{}{}/build-source",
                self.api.url, self.attempt_path
            ))
            // A generated root may include a single supervised correction and rebuild.
            .timeout(Duration::from_secs(if self.base_path.is_none() {
                325
            } else {
                150
            }))
            .json(
                &json!({"input_revision": self.revision, "files": self.edited,
                "tool_call_id": tool_call_id}),
            )
            .send()?;
        report_preview(response, plan_source)
    }
}

pub(super) fn run_project(
    api: &Api,
    attempt_path: &str,
    revision: i64,
    workspace: &Path,
    goal: ProjectGoal,
) -> Result<bool> {
    goal.validate().map_err(|error| error.message)?;
    run_files(api, attempt_path, revision, workspace, goal.files())
}

pub(super) fn run_files(
    api: &Api,
    attempt_path: &str,
    revision: i64,
    workspace: &Path,
    files: BTreeMap<String, String>,
) -> Result<bool> {
    let mut source = SourceWorkspace::empty(api, attempt_path, revision, workspace)?;
    for (path, text) in files {
        let create = SourceEdit::Create { path, text };
        let clock = StageClock::start();
        let bytes = source.apply(&create)?.as_bytes();
        api.post(&format!("{attempt_path}/events"), json!({
            "input_revision": revision, "stage": "source_tool", "message": format!("已创建 {}。", create.path()),
            "source_tool": SourceObservation::CreateSourceFile {
                path: create.path().into(), sha256: format!("{:x}", Sha256::digest(bytes)), byte_length: bytes.len(),
            },
            "tool_timing": clock.tool(ToolName::CreateSourceFile, ToolStatus::Completed),
        }))?.error_for_status()?;
    }
    Ok(source.build("initial_source_project")?.is_some())
}

pub(super) fn run(
    ctx: &RunContext<'_>,
    goal: SourceGoal,
    checkpoint: Option<Value>,
) -> Result<bool> {
    goal.validate().map_err(|error| error.message)?;
    if let Some(text) = goal.text {
        let saved: Option<SourceCheckpoint> = checkpoint.map(serde_json::from_value).transpose()?;
        let mut decide = super::source_policy::Offline::with_message(&text, goal.message.as_ref());
        if let Some(saved) = &saved {
            saved
                .bind(ctx.base_id, &goal.source_commit_id)
                .map_err(|e| e.message)?;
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
    Ok(source.build("versioned_source")?.is_some())
}
