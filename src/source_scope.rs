//! Scope enforcement for the two parameters of the controlled public B producer.
//! This is a fixed source contract, not a geometry-to-source inference mechanism.
use crate::{
    snapshot::hash,
    source_checkpoint::SourceCheckpoint,
    source_edit::{SourceEdit, SourceGoal},
    store::{Error, Result},
};
use serde_json::Value;
use std::collections::BTreeMap;

const MODEL: &str = "model.py";
const PUBLIC_MODEL: &str = include_str!("../artifacts/cad-sample/source/model.py");

/// Remove one leading, independent scope clause; do not search within a sentence.
pub fn strip_bore_scope(text: &str) -> Option<&str> {
    let remaining = text.trim_start().strip_prefix("四个都改")?.trim_start();
    let separator = remaining.chars().next()?;
    if !matches!(separator, '，' | ',' | '；' | ';') {
        return None;
    }
    let command = &remaining[separator.len_utf8()..];
    (!command.trim().is_empty()).then_some(command)
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Parameter {
    Opening,
    Bore,
}

impl Parameter {
    fn command(self) -> &'static str {
        match self {
            Self::Opening => "开口半径改为",
            Self::Bore => "通孔半径改为",
        }
    }

    fn field(self) -> &'static str {
        match self {
            Self::Opening => "\"fan_opening_radius\":",
            Self::Bore => "\"hole_radius\":",
        }
    }

    fn name(self) -> &'static str {
        match self {
            Self::Opening => "fan_opening_radius",
            Self::Bore => "hole_radius",
        }
    }

    fn accepts(self, value: f64) -> bool {
        value.is_finite()
            && match self {
                Self::Opening => (10.0..=15.0).contains(&value),
                Self::Bore => (1.2..=2.2).contains(&value),
            }
    }
}

/// Authorize only a complete current statement containing a unique named bore value.
pub fn confirmed_bore_radius(text: &str) -> Option<f64> {
    let command = strip_bore_scope(text)?.trim();
    let command = command
        .strip_suffix('。')
        .or_else(|| command.strip_suffix('.'))
        .unwrap_or(command)
        .trim_end();
    let mut opening = None;
    let mut bore = None;
    for clause in command.split(['，', ',', '；', ';']) {
        let clause = clause.trim();
        let clause = clause
            .strip_prefix('把')
            .or_else(|| clause.strip_prefix('将'))
            .unwrap_or(clause);
        let (parameter, value) =
            [Parameter::Opening, Parameter::Bore]
                .into_iter()
                .find_map(|parameter| {
                    clause
                        .strip_prefix(parameter.command())
                        .map(|value| (parameter, value))
                })?;
        let value = value
            .trim()
            .strip_suffix("mm")?
            .trim()
            .parse::<f64>()
            .ok()?;
        if !parameter.accepts(value) {
            return None;
        }
        let slot = match parameter {
            Parameter::Opening => &mut opening,
            Parameter::Bore => &mut bore,
        };
        if slot.replace(value).is_some() {
            return None;
        }
    }
    bore
}

fn rejected(message: &str) -> Error {
    Error::new(422, "source_scope_mismatch", message)
}

fn public_identity(identity: &Value) -> Result<()> {
    if identity["model_uid"] != "fan-seat-sample"
        || identity["part_id"] != "fan-seat"
        || identity["version"] != "b-counterbore"
    {
        return Err(rejected("源码对话只支持受控公开 B 样件的开口和通孔参数。"));
    }
    Ok(())
}

// Return the literal's surrounding bytes so changing indentation, expressions,
// another key, a comment, or executable text cannot masquerade as a numeric edit.
fn numeric_line(line: &str) -> Option<(Parameter, f64, &str, &str)> {
    if line.contains(['\r', '\n']) {
        return None;
    }
    let body = line.trim_end_matches([' ', '\t']);
    let indented = body.trim_start_matches([' ', '\t']);
    if indented.len() == body.len() {
        return None;
    }
    let (parameter, value) =
        [Parameter::Opening, Parameter::Bore]
            .into_iter()
            .find_map(|parameter| {
                indented
                    .strip_prefix(parameter.field())
                    .map(|value| (parameter, value))
            })?;
    let number = value.strip_suffix(',')?;
    let literal = number.trim_matches([' ', '\t']);
    if literal.is_empty()
        || !literal
            .bytes()
            .all(|byte| byte.is_ascii_digit() || matches!(byte, b'.' | b'+' | b'-' | b'e' | b'E'))
    {
        return None;
    }
    let parsed = literal
        .parse::<f64>()
        .ok()
        .filter(|value| value.is_finite())?;
    let start =
        body.len() - value.len() + number.len() - number.trim_start_matches([' ', '\t']).len();
    Some((
        parameter,
        parsed,
        &line[..start],
        &line[start + literal.len()..],
    ))
}

fn parameter_line(model: &str, parameter: Parameter) -> Option<&str> {
    let lines = model.lines().collect::<Vec<_>>();
    let mut definitions = lines
        .iter()
        .enumerate()
        .filter(|(_, line)| **line == "PARAMETERS = {");
    let (start, _) = definitions.next()?;
    if definitions.next().is_some() {
        return None;
    }
    let body = lines.get(start + 1..)?;
    let end = body.iter().position(|line| *line == "}")?;
    let mut candidates = body[..end]
        .iter()
        .filter(|line| line.contains(parameter.name()));
    let line = *candidates.next()?;
    (candidates.next().is_none()
        && numeric_line(line).is_some_and(|(key, _, _, _)| key == parameter))
    .then_some(line)
}

fn normalized_model(model: &str) -> Option<String> {
    let mut normalized = model.to_owned();
    for parameter in [Parameter::Opening, Parameter::Bore] {
        let line = parameter_line(model, parameter)?;
        let (_, _, prefix, suffix) = numeric_line(line)?;
        if model.matches(line).count() != 1 {
            return None;
        }
        normalized = normalized.replacen(line, &format!("{prefix}<number>{suffix}"), 1);
    }
    Some(normalized)
}

pub(crate) fn validate_patch(
    identity: &Value,
    goal: &SourceGoal,
    current: &str,
    edit: &SourceEdit,
) -> Result<String> {
    public_identity(identity)?;
    let SourceEdit::Replace {
        path,
        before,
        after,
    } = edit
    else {
        return Err(rejected("源码对话只能替换公开样件的已观察参数行。"));
    };
    if path != MODEL {
        return Err(rejected("源码对话只能修改 model.py 中已支持的参数行。"));
    }
    let (parameter, _, prefix, suffix) =
        numeric_line(before).ok_or_else(|| rejected("源码补丁必须指定完整的纯数值参数行。"))?;
    let (next_parameter, value, next_prefix, next_suffix) = numeric_line(after)
        .ok_or_else(|| rejected("源码补丁必须保留参数名，仅替换数值字面量。"))?;
    if parameter != next_parameter
        || prefix != next_prefix
        || suffix != next_suffix
        || !parameter.accepts(value)
        || parameter_line(current, parameter) != Some(before.as_str())
    {
        return Err(rejected("源码补丁不符合已支持的唯一参数行或数值范围。"));
    }
    if parameter == Parameter::Bore {
        if goal.text.as_deref().and_then(confirmed_bore_radius) != Some(value) {
            return Err(rejected(
                "共享通孔半径会影响四个孔；请本轮明确“四个都改”及完整目标尺寸。",
            ));
        }
        if !matches!((normalized_model(current), normalized_model(PUBLIC_MODEL)),
            (Some(actual), Some(expected)) if actual == expected)
        {
            return Err(rejected(
                "当前源码不符合受控公开 B 四孔模板，不能推定共享通孔修改范围。",
            ));
        }
    }
    edit.apply(Some(current))
}

/// Reconstruct the accepted files from the pinned base under today's scope rules.
/// This also rejects old checkpoints that predate the scope guard.
pub(crate) fn validate_checkpoint(
    identity: &Value,
    goal: &SourceGoal,
    base_files: &BTreeMap<String, String>,
    saved: &SourceCheckpoint,
) -> Result<()> {
    let mut changed = BTreeMap::<String, String>::new();
    for patch in &saved.patches {
        let path = patch.edit.path();
        let original = changed
            .get(path)
            .or_else(|| base_files.get(path))
            .ok_or_else(|| rejected("检查点引用的源码文件不在冻结清单中。"))?;
        let next = validate_patch(identity, goal, original, &patch.edit)?;
        if hash(next.as_bytes()) != patch.sha256 {
            return Err(rejected("检查点补丁摘要与重放的源码不匹配。"));
        }
        changed.insert(path.into(), next);
    }
    if changed != saved.files {
        return Err(rejected("检查点最终文件与受控补丁重放结果不匹配。"));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        contract::ClarificationNeed,
        source_checkpoint::{AcceptedPatch, SOURCE_CHECKPOINT_SCHEMA, SourceCursor},
        source_edit::{COMMAND, SourceMessage, SourceMessageClarification},
    };
    use serde_json::json;

    fn identity() -> Value {
        json!({"model_uid":"fan-seat-sample", "part_id":"fan-seat", "version":"b-counterbore"})
    }

    fn goal(text: &str) -> SourceGoal {
        SourceGoal {
            command: COMMAND.into(),
            source_commit_id: "a".repeat(40),
            edits: vec![],
            text: Some(text.into()),
            message: None,
            target_pick: None,
            model_intent: None,
            parameter: None,
        }
    }

    fn bore(after: &str) -> SourceEdit {
        SourceEdit::Replace {
            path: MODEL.into(),
            before: "    \"hole_radius\": 1.7,".into(),
            after: after.into(),
        }
    }

    #[test]
    fn scope_is_one_leading_clause_and_complete_unique_named_dimensions() {
        assert_eq!(
            strip_bore_scope(" 四个都改； 通孔半径改为 1.9 mm"),
            Some(" 通孔半径改为 1.9 mm")
        );
        assert_eq!(
            confirmed_bore_radius("四个都改，通孔半径改为 1.9 mm"),
            Some(1.9)
        );
        assert_eq!(
            confirmed_bore_radius("四个都改; 开口半径改为 12 mm, 通孔半径改为 1.9 mm。"),
            Some(1.9)
        );
        for text in [
            "通孔半径改为 1.9 mm",
            "不要四个都改，通孔半径改为 1.9 mm",
            "四个都改动，通孔半径改为 1.9 mm",
            "四个都改",
            "四个都改，1.9 mm",
            "四个都改，通孔半径改为 1.9",
            "四个都改，通孔半径改为 NaN mm",
            "四个都改，通孔半径改为 2.3 mm",
            "四个都改，通孔半径改为 1.9 mm，通孔半径改为 2 mm",
            "四个都改，通孔半径改为 1.9 mm，但只改一个",
            "四个都改，开口半径改为 12 mm",
            "四个都改，通孔半径改为 1.9 mm，",
            "四个都改，，通孔半径改为 1.9 mm",
        ] {
            assert!(confirmed_bore_radius(text).is_none(), "{text}");
        }
    }

    #[test]
    fn bore_requires_current_authorization_and_matching_value() {
        let edit = bore("    \"hole_radius\": 1.9,");
        for text in [
            "通孔半径改为 1.9 mm",
            "四个都改",
            "1.9 mm",
            "四个都改，通孔半径改为 2 mm",
        ] {
            assert!(validate_patch(&identity(), &goal(text), PUBLIC_MODEL, &edit).is_err());
        }
        let mut previous_scope = goal("1.9 mm");
        previous_scope.message = Some(SourceMessage {
            message_id: 2,
            attachments: vec![],
            clarification: Some(SourceMessageClarification {
                attempt_id: "00000000-0000-0000-0000-000000000001".into(),
                need: ClarificationNeed::SourceBoreValue,
                text: "四个都改，通孔半径改为 1.9 mm".into(),
            }),
        });
        assert!(validate_patch(&identity(), &previous_scope, PUBLIC_MODEL, &edit).is_err());
        assert!(
            validate_patch(
                &identity(),
                &goal("四个都改，通孔半径改为 1.9 mm"),
                PUBLIC_MODEL,
                &edit
            )
            .is_ok()
        );
    }

    #[test]
    fn other_files_expressions_and_changed_geometry_are_rejected() {
        let request = goal("四个都改，通孔半径改为 1.9 mm");
        for after in [
            "    \"hole_radius\": 1.7 + 0.2,",
            "    \"hole_radius\": 1.9,\n    \"width\": 100,",
            "    'hole_radius': 1.9,",
        ] {
            assert!(validate_patch(&identity(), &request, PUBLIC_MODEL, &bore(after)).is_err());
        }
        let mut elsewhere = bore("    \"hole_radius\": 1.9,");
        if let SourceEdit::Replace { path, .. } = &mut elsewhere {
            *path = "other.py".into();
        }
        assert!(validate_patch(&identity(), &request, PUBLIC_MODEL, &elsewhere).is_err());
        let changed_geometry = PUBLIC_MODEL.replace("[-18.0, -18.0]", "[-17.0, -18.0]");
        assert!(
            validate_patch(
                &identity(),
                &request,
                &changed_geometry,
                &bore("    \"hole_radius\": 1.9,")
            )
            .is_err()
        );
        let wrong_identity =
            json!({"model_uid":"other", "part_id":"fan-seat", "version":"b-counterbore"});
        assert!(
            validate_patch(
                &wrong_identity,
                &request,
                PUBLIC_MODEL,
                &bore("    \"hole_radius\": 1.9,")
            )
            .is_err()
        );
    }

    #[test]
    fn opening_keeps_its_existing_parameter_contract_without_bore_scope() {
        let edit = SourceEdit::Replace {
            path: MODEL.into(),
            before: "    \"fan_opening_radius\": 13.0,".into(),
            after: "    \"fan_opening_radius\": 12.0,".into(),
        };
        let changed = validate_patch(
            &identity(),
            &goal("开口半径改为 12 mm"),
            PUBLIC_MODEL,
            &edit,
        )
        .unwrap();
        assert!(changed.contains("    \"hole_radius\": 1.7,"));
        assert!(
            validate_patch(
                &identity(),
                &goal("四个都改，通孔半径改为 1.9 mm"),
                &changed,
                &bore("    \"hole_radius\": 1.9,")
            )
            .is_ok()
        );
    }

    #[test]
    fn build_replay_rechecks_old_authorization_hashes_and_final_files() {
        let edit = bore("    \"hole_radius\": 1.9,");
        let changed = edit.apply(Some(PUBLIC_MODEL)).unwrap();
        let mut saved = SourceCheckpoint {
            schema: SOURCE_CHECKPOINT_SCHEMA.into(),
            base_preview_id: "base".into(),
            source_commit_id: "a".repeat(40),
            patches: vec![AcceptedPatch {
                edit,
                sha256: hash(changed.as_bytes()),
            }],
            files: BTreeMap::from([(MODEL.into(), changed)]),
            cursor: SourceCursor { next: 1, turns: 3 },
        };
        let base = BTreeMap::from([(MODEL.into(), PUBLIC_MODEL.into())]);
        assert!(
            validate_checkpoint(&identity(), &goal("通孔半径改为 1.9 mm"), &base, &saved).is_err()
        );
        let allowed = goal("四个都改，通孔半径改为 1.9 mm");
        validate_checkpoint(&identity(), &allowed, &base, &saved).unwrap();
        saved
            .files
            .insert("other.py".into(), "print('unexpected')".into());
        assert!(validate_checkpoint(&identity(), &allowed, &base, &saved).is_err());
        saved.files.remove("other.py");
        saved.patches[0].sha256 = "0".repeat(64);
        assert!(validate_checkpoint(&identity(), &allowed, &base, &saved).is_err());
    }
}
