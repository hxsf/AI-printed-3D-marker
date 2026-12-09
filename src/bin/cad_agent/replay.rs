//! Local scripted model replay. The driver chooses typed actions; the tools own all I/O.
use super::decision::{self, Decision};
use super::{
    PLAN_SCHEMA, Plan, Result, RunContext, build_candidate, report_preview, resolve_annotation,
};
use marker_m1::contract::{
    ClarificationNeed, ProgressStage, RecessDialogue, RecessGoal, SCRIPTED_CHECKPOINT_SCHEMA,
    SCRIPTED_SECTION_NORMAL, SCRIPTED_SECTION_ORIGIN, SCRIPTED_SECTION_TITLE, ScriptedCheckpoint,
    ScriptedStep,
};
use serde_json::{Value, json};
use uuid::Uuid;

const MAX_TURNS: usize = 8;

enum Observation {
    Start,
    Committed(ScriptedStep),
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
        Observation::Committed(ScriptedStep::Acknowledged) => Turn::Use(Tool::InspectBase),
        Observation::Committed(ScriptedStep::Inspected { .. }) => Turn::Use(Tool::ResolveFace),
        Observation::Committed(ScriptedStep::Resolved { .. }) => Turn::Use(Tool::BuildPreview),
        Observation::Committed(ScriptedStep::Archived { .. }) => Turn::Use(Tool::AttachSection),
        Observation::Done => Turn::Stop,
    }
}

struct BoundEdit {
    annotation_id: String,
    depth_mm: f64,
}

fn check_bound_face(input: &RecessDialogue, base_id: &str) -> Result<()> {
    if input.reference["preview_id"] != base_id
        || input.reference["kind"] != "face"
        || input.reference["entity_id"] != "fan-seat/face-0011"
    {
        return Err("Decision requires the saved public B recess wall on the frozen base".into());
    }
    Ok(())
}

fn ask(ctx: &RunContext<'_>, need: ClarificationNeed) -> Result<bool> {
    ctx.api
        .post(
            &format!("{}/events", ctx.attempt_path),
            json!({
                "input_revision": ctx.revision, "stage": ProgressStage::ScriptedReply,
                "message": need.question(), "clarification": need,
            }),
        )?
        .error_for_status()?;
    Ok(true)
}

pub(super) fn run(ctx: &RunContext<'_>, goal: RecessGoal, saved: Option<Value>) -> Result<bool> {
    run_with_decision(ctx, goal, saved, decision::offline)
}

fn run_with_decision(
    ctx: &RunContext<'_>,
    goal: RecessGoal,
    saved: Option<Value>,
    decide: impl FnOnce(&RecessDialogue) -> Decision,
) -> Result<bool> {
    if let Some(dialogue) = &goal.dialogue {
        check_bound_face(dialogue, ctx.base_id)?;
    }
    let saved = saved
        .map(serde_json::from_value::<ScriptedCheckpoint>)
        .transpose()?;
    let depth_mm = match (goal.depth_mm, goal.dialogue.as_ref(), saved.as_ref()) {
        (Some(depth), None, _) => depth,
        (None, Some(_), Some(checkpoint)) => checkpoint.depth_mm,
        (None, Some(input), None) => match decide(input) {
            Decision::EditDepth(depth) if decision::supported_depth(depth) => depth,
            Decision::EditDepth(_) => return ask(ctx, ClarificationNeed::ValidDepth),
            Decision::Ask(need) => return ask(ctx, need),
        },
        _ => return Err("Expected exactly one depth input".into()),
    };
    let goal = BoundEdit {
        annotation_id: goal.annotation_id,
        depth_mm,
    };
    if goal.annotation_id.is_empty() || !decision::supported_depth(depth_mm) {
        return Err("Expected a saved public sample and a supported recess depth".into());
    }
    let (state, plan_source) = if let Some(saved) = saved {
        if saved.schema != SCRIPTED_CHECKPOINT_SCHEMA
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
    goal: &BoundEdit,
    mut state: Observation,
    plan_source: &str,
    mut model: impl FnMut(&Observation) -> Turn,
) -> Result<bool> {
    for _ in 0..MAX_TURNS {
        state = match (model(&state), state) {
            (Turn::Reply(text), Observation::Start) => commit(
                ctx,
                goal,
                ScriptedStep::Acknowledged,
                ProgressStage::ScriptedReply,
                text,
            )?,
            (Turn::Use(Tool::InspectBase), Observation::Committed(ScriptedStep::Acknowledged)) => {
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
                    ScriptedStep::Inspected {
                        manifest_sha256: digest.into(),
                    },
                    ProgressStage::ScriptedTool,
                    "已读取原模型的冻结清单，后续构建会核对同一份归档。",
                )?
            }
            (
                Turn::Use(Tool::ResolveFace),
                Observation::Committed(ScriptedStep::Inspected { manifest_sha256 }),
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
                    ScriptedStep::Resolved {
                        manifest_sha256,
                        cad_reference,
                    },
                    ProgressStage::ScriptedTool,
                    &message,
                )?
            }
            (
                Turn::Use(Tool::BuildPreview),
                Observation::Committed(ScriptedStep::Resolved {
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
                Observation::Committed(ScriptedStep::Archived {
                    preview_id: id.into(),
                })
            }
            (
                Turn::Use(Tool::AttachSection),
                Observation::Committed(ScriptedStep::Archived { preview_id }),
            ) => {
                ctx.api.post(&format!("{}/previews/{preview_id}/supplements", ctx.attempt_path), json!({
                    "input_revision":ctx.revision, "submission_id":preview_id,
                    "material": {"kind":"section", "title":SCRIPTED_SECTION_TITLE,
                                "origin_mm":SCRIPTED_SECTION_ORIGIN, "normal":SCRIPTED_SECTION_NORMAL},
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
    goal: &BoundEdit,
    completed: ScriptedStep,
    stage: ProgressStage,
    message: &str,
) -> Result<Observation> {
    let saved = ScriptedCheckpoint {
        schema: SCRIPTED_CHECKPOINT_SCHEMA.into(),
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decision_requires_the_exact_bound_sample_face() {
        let request = |preview: &str, entity: &str| RecessDialogue {
            text: "孔深改为 2.30 mm".into(),
            reference: json!({"preview_id":preview,"kind":"face","entity_id":entity}),
            clarification: None,
        };
        assert!(check_bound_face(&request("base", "fan-seat/face-0011"), "base").is_ok());
        assert!(check_bound_face(&request("other", "fan-seat/face-0011"), "base").is_err());
        assert!(check_bound_face(&request("base", "fan-seat/face-0010"), "base").is_err());
    }
}
