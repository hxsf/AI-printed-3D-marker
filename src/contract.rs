use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct StartAttempt {
    pub expected_input_revision: i64,
    pub base_preview_id: Option<String>,
    pub goal: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct RecessGoal {
    pub command: String,
    pub annotation_id: String,
    pub depth_mm: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub demo: Option<RecessSource>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct RecessSource {
    pub message_id: i64,
    pub attachment_id: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct StartRecessEdit {
    pub expected_input_revision: i64,
    pub message_id: i64,
    pub attachment_id: String,
    pub depth_mm: f64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CorrectRecessEdit {
    pub input_revision: i64,
    pub depth_mm: f64,
}

pub const RECESS_COMMAND: &str = "set_recess_depth";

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
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ProgressStage {
    CadBuild,
}
