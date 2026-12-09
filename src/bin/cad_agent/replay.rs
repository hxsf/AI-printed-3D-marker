//! Local scripted model replay. The driver chooses typed actions; the tools own all I/O.
use super::{
    PLAN_SCHEMA, Plan, Result, RunContext, build_candidate, report_preview, resolve_annotation,
};
use marker_m1::contract::{ProgressStage, RecessGoal};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use uuid::Uuid;

const CHECKPOINT_SCHEMA: &str = "scripted-cad-dialogue/v1";
const MAX_TURNS: usize = 8;

#[derive(Deserialize, Serialize)]
#[serde(tag = "step", rename_all = "snake_case", deny_unknown_fields)]
enum SavedStep {
    Acknowledged,
    Inspected {
        manifest_sha256: String,
    },
    Resolved {
        manifest_sha256: String,
        cad_reference: Value,
    },
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Checkpoint {
    schema: String,
    base_preview_id: String,
    annotation_id: String,
    depth_mm: f64,
    completed: SavedStep,
}

enum Observation {
    Start,
    Committed(SavedStep),
    Archived(String),
    Done,
}

enum Tool {
    InspectBase,
    ResolveFace,
    BuildPreview,
    AttachSection,
}

enum Turn {
    Reply(&'static str),
    Use(Tool),
    Stop,
}

fn script(state: &Observation) -> Turn {
    match state {
        Observation::Start => Turn::Reply("收到。我会先核对原模型和标注，再按指定孔深构建候选。"),
        Observation::Committed(SavedStep::Acknowledged) => Turn::Use(Tool::InspectBase),
        Observation::Committed(SavedStep::Inspected { .. }) => Turn::Use(Tool::ResolveFace),
        Observation::Committed(SavedStep::Resolved { .. }) => Turn::Use(Tool::BuildPreview),
        Observation::Archived(_) => Turn::Use(Tool::AttachSection),
        Observation::Done => Turn::Stop,
    }
}

pub(super) fn run(ctx: &RunContext<'_>, goal: RecessGoal, saved: Option<Value>) -> Result<bool> {
    if goal.demo.is_none()
        || goal.annotation_id.is_empty()
        || !(0.0 < goal.depth_mm && goal.depth_mm < 6.0)
    {
        return Err("Expected a saved public sample and a supported recess depth".into());
    }
    let (state, plan_source) = if let Some(saved) = saved {
        let saved: Checkpoint = serde_json::from_value(saved)?;
        if saved.schema != CHECKPOINT_SCHEMA
            || saved.base_preview_id != ctx.base_id
            || saved.annotation_id != goal.annotation_id
            || saved.depth_mm != goal.depth_mm
        {
            return Err("Saved dialogue step does not match the attempt's immutable inputs".into());
        }
        ctx.api
            .post(
                &format!("{}/events", ctx.attempt_path),
                json!({
                    "input_revision": ctx.revision, "stage": ProgressStage::ScriptedReply,
                    "message": "已从 API 检查点继续，保留此前完成的工具结果。",
                }),
            )?
            .error_for_status()?;
        (Observation::Committed(saved.completed), "api_checkpoint")
    } else {
        (Observation::Start, "scripted_replay")
    };
    drive(ctx, &goal, state, plan_source, script)
}

fn drive(
    ctx: &RunContext<'_>,
    goal: &RecessGoal,
    mut state: Observation,
    plan_source: &str,
    mut model: impl FnMut(&Observation) -> Turn,
) -> Result<bool> {
    for _ in 0..MAX_TURNS {
        state = match (model(&state), state) {
            (Turn::Reply(text), Observation::Start) => commit(
                ctx,
                goal,
                SavedStep::Acknowledged,
                ProgressStage::ScriptedReply,
                text,
            )?,
            (Turn::Use(Tool::InspectBase), Observation::Committed(SavedStep::Acknowledged)) => {
                let base: Value = ctx.api.get(ctx.base_path)?.json()?;
                let digest = base["snapshot"]["manifest_sha256"]
                    .as_str()
                    .ok_or("Base has no frozen manifest")?;
                if base["id"] != ctx.base_id
                    || base["binding_status"] != "bound"
                    || !base["sample_recess_wall"].is_string()
                {
                    return Err(
                        "Scripted tools are limited to the original bound public recess sample"
                            .into(),
                    );
                }
                commit(
                    ctx,
                    goal,
                    SavedStep::Inspected {
                        manifest_sha256: digest.into(),
                    },
                    ProgressStage::ScriptedTool,
                    "已读取原模型的冻结清单，后续构建会核对同一份归档。",
                )?
            }
            (
                Turn::Use(Tool::ResolveFace),
                Observation::Committed(SavedStep::Inspected { manifest_sha256 }),
            ) => {
                let cad_reference = resolve_annotation(ctx, &goal.annotation_id)?;
                let wall = cad_reference["element_id"]
                    .as_str()
                    .ok_or("Resolved face has no native ID")?;
                let message = format!(
                    "已解析原模型的 CAD 孔壁（{wall}），将按 {:.2} mm 构建。",
                    goal.depth_mm
                );
                commit(
                    ctx,
                    goal,
                    SavedStep::Resolved {
                        manifest_sha256,
                        cad_reference,
                    },
                    ProgressStage::ScriptedTool,
                    &message,
                )?
            }
            (
                Turn::Use(Tool::BuildPreview),
                Observation::Committed(SavedStep::Resolved {
                    manifest_sha256,
                    cad_reference,
                }),
            ) => {
                let plan = Plan {
                    schema: PLAN_SCHEMA.into(),
                    base_preview_id: ctx.base_id.into(),
                    annotation_id: Some(goal.annotation_id.clone()),
                    depth_mm: goal.depth_mm,
                    cad_reference: Some(cad_reference),
                };
                let response = build_candidate(ctx, &plan, true, Some(&manifest_sha256))?;
                let Some(preview) = report_preview(response, plan_source)? else {
                    return Ok(false);
                };
                let id = preview["id"].as_str().ok_or("Missing API preview ID")?;
                Uuid::parse_str(id)?;
                Observation::Archived(id.into())
            }
            (Turn::Use(Tool::AttachSection), Observation::Archived(preview)) => {
                ctx.api.post(&format!("{}/previews/{preview}/supplements", ctx.attempt_path), json!({
                    "input_revision":ctx.revision, "submission_id":Uuid::new_v4().to_string(),
                    "material": {"kind":"section", "title":"Y = 18 mm · 本地回放精确剖面", "origin_mm":[0,18,0], "normal":[0,-1,0]},
                }))?.error_for_status()?;
                Observation::Done
            }
            (Turn::Stop, Observation::Done) => return Ok(true),
            _ => return Err("Model selected an action outside the scripted CAD workflow".into()),
        };
    }
    Err("Scripted dialogue exceeded its turn limit".into())
}

fn commit(
    ctx: &RunContext<'_>,
    goal: &RecessGoal,
    completed: SavedStep,
    stage: ProgressStage,
    message: &str,
) -> Result<Observation> {
    let saved = Checkpoint {
        schema: CHECKPOINT_SCHEMA.into(),
        base_preview_id: ctx.base_id.into(),
        annotation_id: goal.annotation_id.clone(),
        depth_mm: goal.depth_mm,
        completed,
    };
    ctx.api.post(&format!("{}/checkpoint", ctx.attempt_path), json!({
        "input_revision":ctx.revision, "checkpoint":saved, "progress":{"stage":stage,"message":message},
    }))?.error_for_status()?;
    Ok(Observation::Committed(saved.completed))
}
