//! Drive one bounded source dialogue. Each decision sees the previous actual tool result.
use super::{Result, RunContext, gate, source::SourceWorkspace};
use marker_m1::{
    contract::ClarificationNeed,
    operation_trace::{StageClock, ToolName, ToolStatus, ToolTiming},
    source_checkpoint::{
        AcceptedPatch, MAX_SOURCE_TURNS, SOURCE_PATCH_SCHEMA, SourceCheckpoint, SourceCursor,
        SourcePatchRequest,
    },
    source_edit::{SourceEdit, SourceObservation},
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

pub(super) enum Action {
    List,
    Read {
        path: String,
        first_line: usize,
        last_line: usize,
    },
    Patch {
        edit: SourceEdit,
        next: usize,
    },
    Build,
    Ask(ClarificationNeed),
    Stop,
}

pub(super) enum Observation {
    Start,
    Listed { identity: Value, paths: Vec<String> },
    Read { path: String, lines: String },
    Patched { path: String, sha256: String },
    Archived { preview: Value },
}

pub(super) fn run(
    ctx: &RunContext<'_>,
    commit: &str,
    saved: Option<SourceCheckpoint>,
    mut decide: impl FnMut(&Observation) -> Action,
) -> Result<bool> {
    let (mut observation, mut workspace, mut accepted, turns) = if let Some(saved) = saved {
        let mut source = SourceWorkspace::open(ctx, commit)?;
        source.restore(&saved)?;
        let last = saved
            .patches
            .last()
            .ok_or("Source checkpoint has no accepted patch")?;
        (
            Observation::Patched {
                path: last.edit.path().into(),
                sha256: last.sha256.clone(),
            },
            Some(source),
            saved.patches.len(),
            saved.cursor.turns,
        )
    } else {
        (Observation::Start, None, 0, 0)
    };
    let mut pause_once = ctx.pause_after;
    for turn in turns..MAX_SOURCE_TURNS {
        let action = decide(&observation);
        if matches!(observation, Observation::Archived { .. }) {
            return match action {
                Action::Stop => Ok(true),
                _ => Err("A source dialogue must stop after archiving its candidate".into()),
            };
        }
        observation = match action {
            Action::List if workspace.is_none() => {
                let clock = StageClock::start();
                let source = SourceWorkspace::open(ctx, commit)?;
                let preview: Value = ctx.api.get(ctx.base_path)?.json()?;
                let paths = source
                    .inventory
                    .iter()
                    .filter_map(|file| file.name.strip_prefix("source/").map(str::to_owned))
                    .collect::<Vec<_>>();
                progress(
                    ctx,
                    "已列出选定版本的源码清单。",
                    SourceObservation::ListSource {
                        source_commit_id: commit.to_owned(),
                        file_count: paths.len(),
                    },
                    clock.tool(ToolName::ListSource, ToolStatus::Completed),
                )?;
                workspace = Some(source);
                Observation::Listed {
                    identity: preview["cad_identity"].clone(),
                    paths,
                }
            }
            Action::Read {
                path,
                first_line,
                last_line,
            } => {
                if first_line == 0 || last_line < first_line || last_line - first_line >= 64 {
                    return Err("ReadSource needs an inclusive range of at most 64 lines".into());
                }
                let source = workspace.as_ref().ok_or("ListSource must run first")?;
                let clock = StageClock::start();
                let file = source.read(&path)?;
                let selected = file
                    .lines()
                    .skip(first_line - 1)
                    .take(last_line - first_line + 1)
                    .collect::<Vec<_>>();
                if selected.is_empty() {
                    return Err("ReadSource range starts beyond the file".into());
                }
                let lines = selected.join("\n");
                if lines.len() > 12 * 1024 {
                    return Err("Source tool result exceeds the line excerpt limit".into());
                }
                progress(
                    ctx,
                    &format!("已读取 {path} 的指定行。"),
                    SourceObservation::ReadSource {
                        path: path.clone(),
                        first_line,
                        last_line: first_line - 1 + selected.len(),
                        sha256: format!("{:x}", Sha256::digest(file.as_bytes())),
                    },
                    clock.tool(ToolName::ReadSource, ToolStatus::Completed),
                )?;
                Observation::Read { path, lines }
            }
            Action::Patch { edit, next } => {
                let SourceEdit::Replace { path, before, .. } = &edit else {
                    return Err("Source dialogue patches must replace an observed fragment".into());
                };
                if !matches!(&observation, Observation::Read { path: read, lines }
                    if read == path && lines.contains(before))
                {
                    return Err(
                        "PatchSource needs a fragment from the previous ReadSource result".into(),
                    );
                }
                let source = workspace.as_mut().ok_or("ListSource must run first")?;
                let path = path.clone();
                let clock = StageClock::start();
                let edited = source.apply(&edit)?;
                let sha256 = format!("{:x}", Sha256::digest(edited.as_bytes()));
                let checkpoint = SourcePatchRequest {
                    schema: SOURCE_PATCH_SCHEMA.into(),
                    expected_patches: accepted,
                    patch: AcceptedPatch {
                        edit,
                        sha256: sha256.clone(),
                    },
                    cursor: SourceCursor {
                        next,
                        turns: turn + 1,
                    },
                    tool_timing: Some(clock.tool(ToolName::PatchSource, ToolStatus::Completed)),
                };
                ctx.api
                    .post(
                        &format!("{}/checkpoint", ctx.attempt_path),
                        json!({
                            "input_revision": ctx.revision, "checkpoint": checkpoint,
                        }),
                    )?
                    .error_for_status()?;
                accepted += 1;
                gate(pause_once.take(), "source-patch")?;
                Observation::Patched { path, sha256 }
            }
            Action::Build if accepted > 0 => {
                let source = workspace.as_ref().ok_or("ListSource must run first")?;
                let Some(preview) = source.build("source_dialogue")? else {
                    return Ok(false);
                };
                Observation::Archived { preview }
            }
            Action::Ask(need) => {
                ctx.api
                    .post(
                        &format!("{}/events", ctx.attempt_path),
                        json!({
                            "input_revision": ctx.revision, "stage": "scripted_reply",
                            "message": need.question(), "clarification": need,
                        }),
                    )?
                    .error_for_status()?;
                return Ok(true);
            }
            _ => return Err("Invalid action in source dialogue".into()),
        };
    }
    Err("Source dialogue exceeded its tool turn limit".into())
}

fn progress(
    ctx: &RunContext<'_>,
    message: &str,
    tool: SourceObservation,
    timing: ToolTiming,
) -> Result<()> {
    ctx.api
        .post(
            &format!("{}/events", ctx.attempt_path),
            json!({
                "input_revision": ctx.revision, "stage": "source_tool",
                "message": message, "source_tool": tool, "tool_timing": timing,
            }),
        )?
        .error_for_status()?;
    Ok(())
}
