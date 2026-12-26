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
    pub depth_mm: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dialogue: Option<RecessDialogue>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub demo: Option<RecessSource>,
}

#[derive(Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct RecessDialogue {
    pub text: String,
    pub reference: Value,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub clarification: Option<ClarificationSource>,
}

#[derive(Deserialize, Serialize, Clone, Copy, PartialEq, Eq, Debug)]
#[serde(rename_all = "snake_case")]
pub enum ClarificationNeed {
    Target,
    Depth,
    ValidDepth,
    SourceQuestion,
    SourceTargets,
    SourceOpeningValue,
    SourceBoreValue,
    SourceBoreScope,
    SourceWasherDiameter,
    SourceWasherCommand,
    SourceWasherParameter,
    SourceWasherThickness,
    SourcePocketDepth,
    SourcePocketIncrement,
    SourceLayout,
    SourceUnchanged,
    InitialProjectDimensions,
}

impl ClarificationNeed {
    pub(crate) fn is_initial_project(self) -> bool {
        self == Self::InitialProjectDimensions
    }

    pub(crate) fn is_source(self) -> bool {
        matches!(
            self,
            Self::SourceQuestion
                | Self::SourceTargets
                | Self::SourceOpeningValue
                | Self::SourceBoreValue
                | Self::SourceBoreScope
                | Self::SourceWasherDiameter
                | Self::SourceWasherCommand
                | Self::SourceWasherParameter
                | Self::SourceWasherThickness
                | Self::SourcePocketDepth
                | Self::SourcePocketIncrement
                | Self::SourceLayout
                | Self::SourceUnchanged
        )
    }

    pub(crate) fn is_parameter_question(self) -> bool {
        matches!(
            self,
            Self::SourceWasherParameter
                | Self::SourceWasherThickness
                | Self::SourcePocketDepth
                | Self::SourcePocketIncrement
        )
    }

    pub fn question(self) -> &'static str {
        match self {
            Self::Target => {
                "这次要修改已标注的 B 样件沉孔的孔深吗？请回复「孔深改为 2.4 mm」或说明要改的位置。"
            }
            Self::Depth => "已标注孔壁的目标孔深是多少？请用毫米给出绝对值，例如「2.4 mm」。",
            Self::ValidDepth => {
                "目标孔深是多少？请给出大于 0 mm、小于 6 mm 且不同于原孔深 1.8 mm 的值。"
            }
            Self::SourceQuestion => "请补充本次建模所需的信息。",
            Self::SourceTargets => {
                "要修改开口半径、通孔半径，还是两者？请给出带 mm 的绝对值。公开 B 样件支持开口 10–15 mm、通孔 1.2–2.2 mm。"
            }
            Self::SourceOpeningValue => {
                "开口半径要改到多少？请给出 10–15 mm 的绝对值，例如「开口半径改为 12 mm」。"
            }
            Self::SourceBoreValue => {
                "公开 B 样件的通孔半径是四孔共享参数。请同时确认四孔范围和 1.2–2.2 mm 的绝对值，例如「四个都改，通孔半径改为 1.9 mm」。"
            }
            Self::SourceBoreScope => {
                "现有公开 B 样件的 hole_radius 会同时改变四个通孔及相连的三个锥形孔口。只勾选一个孔不代表同意改四个；当前离线流程不能可靠地只改这个孔。若确认全部修改，请在同一条消息中回复「四个都改，通孔半径改为 1.9 mm」（半径范围 1.2–2.2 mm）。"
            }
            Self::SourceWasherDiameter => {
                "这次只改方垫片的中心通孔。目标直径是多少？请给出 2 mm 到边长减 4 mm 之间的绝对值，最多两位小数，例如「孔径改为 8.8 mm」。"
            }
            Self::SourceWasherCommand => {
                "这次只修改方垫片的中心通孔吗？请单独写明孔径和绝对值，例如「孔径改为 8.8 mm」。只回复数字无法确认修改范围。"
            }
            Self::SourceWasherParameter => {
                "请从所选版本的参数面板中指定一项，写明参数名称和带 mm 的目标绝对值。"
            }
            Self::SourceWasherThickness => {
                "要把所选方垫片的厚度改到多少？请给出 1–30 mm 的绝对值，最多两位小数，例如「5 mm」。"
            }
            Self::SourcePocketDepth => "所选盲槽要加深到多少毫米？请给出目标槽深。",
            Self::SourcePocketIncrement => "要在所选版本上再加深多少毫米？",
            Self::SourceLayout => {
                "选定版本没有可唯一识别的样件参数。请选带开口和通孔参数的公开 B 样件预览，或补充要修改的位置。"
            }
            Self::InitialProjectDimensions => {
                "孔是仅供螺丝穿过，还是要与螺纹配合？请确认用途，并给出方垫片边长、厚度或中心通孔直径中尚未明确的尺寸（mm）。"
            }
            Self::SourceUnchanged => {
                "选定版本已经是这些尺寸。请给出不同的目标值，或选择另一个基准版本。"
            }
        }
    }
}

#[derive(Deserialize, Serialize, PartialEq, Debug)]
#[serde(deny_unknown_fields)]
pub struct ClarificationSource {
    pub attempt_id: String,
    pub need: ClarificationNeed,
}

pub const CLARIFICATION_SCHEMA: &str = "scripted-cad-clarification/v1";

pub(crate) fn pending_clarification(attempt: &Value) -> Option<ClarificationNeed> {
    (attempt["state"] == "completed" && attempt["checkpoint"]["schema"] == CLARIFICATION_SCHEMA)
        .then(|| serde_json::from_value(attempt["checkpoint"]["need"].clone()).ok())
        .flatten()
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
    pub depth_mm: Option<f64>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CorrectRecessEdit {
    pub input_revision: i64,
    pub depth_mm: Option<f64>,
    pub source: Option<RecessSource>,
}

pub const RECESS_COMMAND: &str = "set_recess_depth";
pub const SCRIPTED_RECESS_COMMAND: &str = "scripted_recess_depth";
pub const SCRIPTED_CHECKPOINT_SCHEMA: &str = "scripted-cad-dialogue/v1";
pub const SCRIPTED_SECTION_TITLE: &str = "Y = 18 mm · 本地回放精确剖面";
pub const SCRIPTED_SECTION_ORIGIN: [f64; 3] = [0.0, 18.0, 0.0];
pub const SCRIPTED_SECTION_NORMAL: [f64; 3] = [0.0, -1.0, 0.0];

#[derive(Deserialize, Serialize)]
#[serde(tag = "step", rename_all = "snake_case", deny_unknown_fields)]
pub enum ScriptedStep {
    Acknowledged,
    Inspected {
        manifest_sha256: String,
    },
    Resolved {
        manifest_sha256: String,
        cad_reference: Value,
    },
    Archived {
        preview_id: String,
    },
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ScriptedCheckpoint {
    pub schema: String,
    pub base_preview_id: String,
    pub annotation_id: String,
    pub depth_mm: f64,
    pub completed: ScriptedStep,
}

impl ScriptedCheckpoint {
    pub(crate) fn archived_preview(attempt: &Value) -> Option<String> {
        RecessGoal::scripted(attempt["goal"].as_str()?)?;
        let checkpoint: Self = serde_json::from_value(attempt["checkpoint"].clone()).ok()?;
        match checkpoint.completed {
            ScriptedStep::Archived { preview_id }
                if checkpoint.schema == SCRIPTED_CHECKPOINT_SCHEMA =>
            {
                Some(preview_id)
            }
            _ => None,
        }
    }
}

impl RecessGoal {
    pub fn scripted(goal: &str) -> Option<Self> {
        serde_json::from_str::<Self>(goal)
            .ok()
            .filter(|goal| goal.command == SCRIPTED_RECESS_COMMAND)
    }
}

pub const MANUAL_RECESS_COMMAND: &str = "set_manual_recess_depth";
pub const RECESS_PARAMETER_ID: &str = "recess_depth_mm";
pub const RECESS_PARAMETER_PROFILE: &str = "fan-seat-b-counterbore/v1";
pub const RECESS_PARAMETER_MIN: f64 = 0.10;
pub const RECESS_PARAMETER_MAX: f64 = 5.90;
pub const RECESS_PARAMETER_STEP: f64 = 0.01;

pub fn manual_recess_value(value: f64) -> Option<f64> {
    let normalized = (value * 100.0).round() / 100.0;
    ((RECESS_PARAMETER_MIN..=RECESS_PARAMETER_MAX).contains(&value)
        && (value - normalized).abs() <= 1e-9)
        .then_some(normalized)
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ManualRecessGoal {
    pub command: String,
    pub depth_mm: f64,
}

impl ManualRecessGoal {
    pub fn read(goal: &str) -> Option<Self> {
        serde_json::from_str::<Self>(goal)
            .ok()
            .filter(|goal| goal.command == MANUAL_RECESS_COMMAND)
    }
}

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ParameterEdit {
    pub parameter_id: String,
    pub value: f64,
}

// Only the manual HTTP entry points accept a browser submission identity.
// Message decisions and confirmations share the edit, never this envelope.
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
    pub progress: Option<CheckpointProgress>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CheckpointProgress {
    pub stage: ProgressStage,
    pub message: String,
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
    ScriptedReply,
    ScriptedTool,
    SourceTool,
}
