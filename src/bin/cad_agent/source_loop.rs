//! Drive one bounded source dialogue. Each decision sees the previous actual tool result.
use super::{Result, RunContext, source::SourceWorkspace};
use marker_m1::{
    contract::ClarificationNeed,
    source_edit::{SourceEdit, SourceObservation},
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

const MAX_TURNS: usize = 12;

pub(super) enum Action {
    List,
    Read {
        path: String,
        first_line: usize,
        last_line: usize,
    },
    Patch(SourceEdit),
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
    mut decide: impl FnMut(&Observation) -> Action,
) -> Result<bool> {
    let mut observation = Observation::Start;
    let mut workspace = None;
    let mut edits = Vec::new();
    for _ in 0..MAX_TURNS {
        let action = decide(&observation);
        if matches!(observation, Observation::Archived { .. }) {
            return match action {
                Action::Stop => Ok(true),
                _ => Err("A source dialogue must stop after archiving its candidate".into()),
            };
        }
        observation = match action {
            Action::List if workspace.is_none() => {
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
                )?;
                Observation::Read { path, lines }
            }
            Action::Patch(edit) => {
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
                let edited = source.apply(&edit)?;
                let path = path.clone();
                let sha256 = format!("{:x}", Sha256::digest(edited.as_bytes()));
                progress(
                    ctx,
                    &format!("已在尝试目录修改 {path}。"),
                    SourceObservation::PatchSource {
                        path: path.clone(),
                        sha256: sha256.clone(),
                    },
                )?;
                edits.push(edit);
                Observation::Patched { path, sha256 }
            }
            Action::Build if !edits.is_empty() => {
                let source = workspace.as_ref().ok_or("ListSource must run first")?;
                let Some(preview) = source.build(Some(&edits))? else {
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

fn progress(ctx: &RunContext<'_>, message: &str, tool: SourceObservation) -> Result<()> {
    ctx.api
        .post(
            &format!("{}/events", ctx.attempt_path),
            json!({
                "input_revision": ctx.revision, "stage": "source_tool",
                "message": message, "source_tool": tool,
            }),
        )?
        .error_for_status()?;
    Ok(())
}
