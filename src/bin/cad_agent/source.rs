//! Apply frozen creates or exact replacements to a fresh workspace. Only the API
//! can launch the isolated builder and bind the result to this input revision.
use super::{Api, Attempt, Result};
#[path = "stage_wire.rs"]
mod wire;
use marker_m1 as marker;
use marker_m1::{
    operation_trace::StageClock,
    source_edit::{SourceEdit, SourceGoal, validate_edit},
    source_project::ManagedRoot,
};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fs,
    io::{self, Read, Write},
    path::Path,
    time::Duration,
};

#[derive(Deserialize)]
struct SourceFile {
    name: String,
    byte_length: u64,
    sha256: String,
}

struct Archive {
    path: String,
    inventory: Vec<SourceFile>,
}

impl Archive {
    fn open(api: &Api, preview: &str, commit: &str) -> Result<Self> {
        let path = format!("/v1/previews/{preview}");
        let version: Value = api.get(&format!("{path}/source-version"))?.json()?;
        if version["preview_id"] != preview || version["source"]["source_commit_id"] != commit {
            return Err("Source inventory does not bind the requested commit".into());
        }
        Ok(Self {
            path,
            inventory: serde_json::from_value(version["source"]["files"].clone())?,
        })
    }

    fn original(&self, api: &Api, edit: &SourceEdit) -> Result<Option<String>> {
        let name = format!("source/{}", edit.path());
        let file = self.inventory.iter().find(|file| file.name == name);
        if matches!(edit, SourceEdit::Create { .. }) {
            if file.is_some() {
                return Err("Source file already exists".into());
            }
            return Ok(None);
        }
        let file = file.ok_or("Source file is not in the selected Git inventory")?;
        let bytes = api
            .get(&format!("{}/artifacts/{}", self.path, file.name))?
            .bytes()?;
        if file.byte_length != bytes.len() as u64
            || file.sha256 != format!("{:x}", Sha256::digest(&bytes))
        {
            return Err("Archived source does not match the Git inventory".into());
        }
        Ok(Some(String::from_utf8(bytes.to_vec())?))
    }
}

fn stage_edit(directory: &Path, edit: &SourceEdit, original: Option<&str>) -> Result<String> {
    validate_edit(edit).map_err(|error| error.message)?;
    let content = edit.apply(original).map_err(|error| error.message)?;
    let destination = directory.join(edit.path());
    fs::create_dir_all(destination.parent().ok_or("Source path has no parent")?)?;
    fs::write(&destination, content)?;
    Ok(fs::read_to_string(destination)?)
}

/// The manager forwards one frame and closes the child's stdin. No API client,
/// caller-supplied paths, credentials or project mounts are needed here.
pub(super) fn serve_stage() -> Result<()> {
    let mut request = Vec::new();
    io::stdin()
        .lock()
        .take((wire::MAX_FRAME + 1) as u64)
        .read_to_end(&mut request)?;
    let ops = wire::decode::<wire::Operation>(&request).ok_or("Invalid stage request")?;
    let scratch = tempfile::tempdir_in("/tmp")?;
    let mut files = Vec::with_capacity(ops.len());
    for (index, operation) in ops.into_iter().enumerate() {
        let path = format!("slot-{index}.py");
        let (edit, original) = match operation {
            wire::Operation::Create { text } => (SourceEdit::Create { path, text }, None),
            wire::Operation::Replace {
                original,
                before,
                after,
            } => (
                SourceEdit::Replace {
                    path,
                    before,
                    after,
                },
                Some(original),
            ),
            wire::Operation::ReplaceMany { original, changes } => {
                (SourceEdit::ReplaceMany { path, changes }, Some(original))
            }
        };
        files.push(stage_edit(scratch.path(), &edit, original.as_deref())?);
    }
    scratch.close()?;
    let reply = wire::encode(&files).ok_or("Stage result exceeds frame limit")?;
    io::stdout().lock().write_all(&reply)?;
    Ok(())
}

pub(super) fn run(api: &Api, path: &str, attempt: &Attempt, workspace: &Path) -> Result<bool> {
    let (parent, edits) = if let Some(preview) = &attempt.base_preview_id {
        let goal = SourceGoal::read(&attempt.goal).ok_or("Missing frozen source patch")?;
        goal.validate().map_err(|error| error.message)?;
        if goal.edits.is_empty() {
            return Err("No source patch was authorized".into());
        }
        let parent = Archive::open(api, preview, &goal.source_commit_id)?;
        (Some(parent), goal.edits)
    } else {
        let root = attempt
            .checkpoint
            .as_ref()
            .and_then(ManagedRoot::read)
            .ok_or("Missing frozen root source")?;
        let edits = root
            .files()
            .into_iter()
            .map(|(path, text)| SourceEdit::Create { path, text })
            .collect();
        (None, edits)
    };
    let revision = attempt.input_revision;
    let directory = workspace.join("source-edits");
    fs::create_dir(&directory)?;
    let mut files = BTreeMap::new();
    for edit in edits {
        let clock = StageClock::start();
        let name = edit.path();
        let original = match &parent {
            Some(archive) => archive.original(api, &edit)?,
            None => None,
        };
        let staged = stage_edit(&directory, &edit, original.as_deref())?;
        if parent.is_none() {
            api.post(
                &format!("{path}/events"),
                wire::created(revision, name, &staged, &clock),
            )?
            .error_for_status()?;
        }
        files.insert(name.to_owned(), staged);
    }
    let (event, call_id) = wire::starting(revision, parent.is_none());
    api.post(&format!("{path}/events"), event)?
        .error_for_status()?;
    let (plan_source, timeout) = if parent.is_some() {
        ("versioned_source", 150)
    } else {
        // A generated root may include one supervised correction and rebuild.
        ("initial_source_project", 325)
    };
    let response = api
        .client
        .post(format!("{}{path}/build-source", api.url))
        .timeout(Duration::from_secs(timeout))
        .json(&json!({"input_revision": revision, "files": files, "tool_call_id": call_id}))
        .send()?;
    let status = response.status();
    let body: Value = response.json()?;
    println!(
        "{}",
        json!({"status":status.as_u16(),"body":body,"plan_source":plan_source})
    );
    Ok(status.is_success())
}
