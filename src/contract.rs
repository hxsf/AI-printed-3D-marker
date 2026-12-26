use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct StartAttempt {
    pub expected_input_revision: i64,
    pub base_preview_id: Option<String>,
    pub goal: String,
}

#[derive(Deserialize, Serialize, Clone, Copy, PartialEq, Eq, Debug)]
#[serde(rename_all = "snake_case")]
pub enum ClarificationNeed {
    SourceQuestion,
}
pub const CLARIFICATION_SCHEMA: &str = "cad-clarification/v1";

pub(crate) fn pending_clarification(attempt: &Value) -> Option<ClarificationNeed> {
    (attempt["state"] == "completed" && attempt["checkpoint"]["schema"] == CLARIFICATION_SCHEMA)
        .then(|| serde_json::from_value(attempt["checkpoint"]["need"].clone()).ok())
        .flatten()
}

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ParameterEdit {
    pub parameter_id: String,
    pub value: f64,
}

// A manual edit has its own idempotent submission, separate from chat.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ParameterSubmission<T> {
    #[serde(default, deserialize_with = "parameter_submission_id")]
    pub submission_id: Option<String>,
    #[serde(flatten)]
    pub edit: T,
}

fn parameter_submission_id<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<String>, D::Error> {
    let value = String::deserialize(deserializer)?;
    if !uuid::Uuid::parse_str(&value).is_ok_and(|id| !id.is_nil() && id.to_string() == value) {
        return Err(serde::de::Error::custom(
            "Invalid parameter submission UUID",
        ));
    }
    Ok(Some(value))
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct StartParameterEdit {
    pub expected_input_revision: i64,
    pub base_preview_id: String,
    pub parameter: ParameterEdit,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct CorrectParameterEdit {
    pub input_revision: i64,
    pub parameter: ParameterEdit,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Checkpoint {
    pub input_revision: i64,
    pub checkpoint: Value,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ResumeAttempt {
    pub input_revision: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct StopAttempt {
    pub input_revision: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct FinishAttempt {
    pub input_revision: i64,
    pub outcome: Outcome,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Outcome {
    Completed,
    Failed,
}

#[derive(Clone, Deserialize, Serialize, PartialEq, Eq, Hash)]
#[serde(rename_all = "snake_case")]
pub enum EntityKind {
    Part,
    Face,
    Edge,
}

#[derive(Clone, Deserialize, Serialize, PartialEq, Eq, Hash)]
#[serde(deny_unknown_fields)]
pub struct Entity {
    pub kind: EntityKind,
    pub entity_id: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PreviewInput {
    pub input_revision: i64,
    pub snapshot: SnapshotInput,
    #[serde(default)]
    pub complete: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SnapshotInput {
    pub manifest_base64: String,
    pub artifacts: std::collections::BTreeMap<String, String>,
    pub source_files: std::collections::BTreeMap<String, String>,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct GeometryReference {
    pub preview_id: String,
    pub kind: EntityKind,
    pub entity_id: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MeasurementPick {
    pub reference: GeometryReference,
    pub point_mm: [f64; 3],
    pub max_distance_mm: f64,
}

#[derive(Deserialize)]
#[serde(tag = "operation", rename_all = "snake_case", deny_unknown_fields)]
pub enum CadReviewInput {
    Section {
        section_id: String,
        revision: u64,
        origin_mm: [f64; 3],
        normal: [f64; 3],
    },
    ComparisonSection {
        comparison_id: String,
        part_id: String,
        side: String,
        section_id: String,
        revision: u64,
        origin_mm: [f64; 3],
        normal: [f64; 3],
    },
    PickDirection {
        reference: GeometryReference,
        point_mm: [f64; 3],
        max_distance_mm: f64,
    },
    EdgeLoops {
        edge: Option<GeometryReference>,
        face: Option<GeometryReference>,
    },
    MeasureDistance {
        points: [MeasurementPick; 2],
    },
    MeasureGap {
        references: [GeometryReference; 2],
    },
    // Only the managed planner may supply the two archived part IDs.
    #[serde(skip)]
    PartInterference {
        parts: [String; 2],
    },
    MeasureCircle {
        edge: GeometryReference,
    },
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AnnotationInput {
    pub reference: GeometryReference,
    pub text: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct EventInput {
    pub input_revision: i64,
    pub preview_id: Option<String>,
    pub message: String,
    #[serde(default)]
    pub stage: Option<ProgressStage>,
    pub clarification: Option<ClarificationNeed>,
    pub source_tool: Option<crate::source_edit::SourceObservation>,
    #[serde(default)]
    pub tool_timing: Option<crate::operation_trace::ToolTiming>,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ProgressStage {
    CadBuild,
    ModelReply,
    SourceTool,
}
