use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct StartAttempt {
    pub expected_input_revision: i64,
    pub base_preview_id: Option<String>,
    pub goal: String,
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

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct GeometryReference {
    pub preview_id: String,
    pub kind: EntityKind,
    pub entity_id: String,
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
}
