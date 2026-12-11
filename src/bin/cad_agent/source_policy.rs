//! Replaceable offline decision policy for two explicit public fan-seat dimensions.
use super::source_loop::{Action, Observation};
use marker_m1::{
    contract::ClarificationNeed,
    source_edit::{SourceEdit, SourceMessage, SourceMessageClarification},
    source_scope::{confirmed_bore_radius, strip_bore_scope},
};

const MODEL: &str = "model.py";

#[derive(Clone, Copy, PartialEq)]
enum Dimension {
    Opening,
    Bore,
}

impl Dimension {
    fn command(self) -> &'static str {
        match self {
            Self::Opening => "开口半径改为",
            Self::Bore => "通孔半径改为",
        }
    }

    fn parameter(self) -> &'static str {
        match self {
            Self::Opening => "\"fan_opening_radius\":",
            Self::Bore => "\"hole_radius\":",
        }
    }

    fn missing_value(self) -> ClarificationNeed {
        match self {
            Self::Opening => ClarificationNeed::SourceOpeningValue,
            Self::Bore => ClarificationNeed::SourceBoreValue,
        }
    }

    fn accepts(self, value: f64) -> bool {
        match self {
            Self::Opening => (10.0..=15.0).contains(&value),
            Self::Bore => (1.2..=2.2).contains(&value),
        }
    }
}

pub(super) struct Offline {
    requested: Result<Vec<(Dimension, f64)>, ClarificationNeed>,
    current: usize,
    applied: bool,
}

impl Offline {
    pub fn new(text: &str) -> Self {
        Self {
            requested: parse(text),
            current: 0,
            applied: false,
        }
    }

    pub fn with_message(text: &str, message: Option<&SourceMessage>) -> Self {
        let Some(previous) = message.and_then(|message| message.clarification.as_ref()) else {
            return Self::new(text);
        };
        // Attachment identities remain evidence about their original previews. Only the
        // named parameter in text and the selected source tool result control a patch.
        Self {
            requested: parse_reply(text, previous),
            current: 0,
            applied: false,
        }
    }

    pub fn restore(&mut self, next: usize) -> super::Result<()> {
        if !self
            .requested
            .as_ref()
            .is_ok_and(|items| (1..=items.len()).contains(&next))
        {
            return Err("Saved decision position does not match the accepted user request".into());
        }
        self.current = next;
        self.applied = true;
        Ok(())
    }

    pub fn next(&mut self, observation: &Observation) -> Action {
        let requested = match &self.requested {
            Ok(requested) => requested,
            Err(need) => return Action::Ask(*need),
        };
        match observation {
            Observation::Start => Action::List,
            Observation::Listed { identity, paths } => {
                if identity["model_uid"] == "fan-seat-sample"
                    && identity["part_id"] == "fan-seat"
                    && identity["version"] == "b-counterbore"
                    && paths.iter().any(|path| path == MODEL)
                {
                    read_parameters()
                } else {
                    Action::Ask(ClarificationNeed::SourceLayout)
                }
            }
            Observation::Read { path, lines } => {
                // The exact before text and current value come from this tool result.
                let (dimension, value) = requested[self.current];
                let Some((before, current)) = parameter_line(lines, dimension) else {
                    return Action::Ask(ClarificationNeed::SourceLayout);
                };
                self.current += 1;
                if current == value {
                    return self.advance();
                }
                self.applied = true;
                let indentation = &before[..before.len() - before.trim_start().len()];
                let after = format!("{indentation}{} {value:?},", dimension.parameter());
                Action::Patch {
                    edit: SourceEdit::Replace {
                        path: path.clone(),
                        before: before.into(),
                        after,
                    },
                    next: self.current,
                }
            }
            Observation::Patched { path, sha256 } if path == MODEL && sha256.len() == 64 => {
                self.advance()
            }
            Observation::Patched { .. } => Action::Ask(ClarificationNeed::SourceLayout),
            Observation::Archived { preview } if preview["id"].is_string() => Action::Stop,
            Observation::Archived { .. } => Action::Ask(ClarificationNeed::SourceLayout),
        }
    }

    fn advance(&self) -> Action {
        if self
            .requested
            .as_ref()
            .is_ok_and(|values| self.current < values.len())
        {
            read_parameters()
        } else if self.applied {
            Action::Build
        } else {
            Action::Ask(ClarificationNeed::SourceUnchanged)
        }
    }
}

fn read_parameters() -> Action {
    Action::Read {
        path: MODEL.into(),
        first_line: 1,
        last_line: 32,
    }
}

fn parse_reply(
    text: &str,
    previous: &SourceMessageClarification,
) -> Result<Vec<(Dimension, f64)>, ClarificationNeed> {
    let named = parse(text);
    // A complete named reply is an explicit new statement, not a scalar completion.
    if named.is_ok()
        || matches!(named, Err(ClarificationNeed::SourceBoreScope))
        || [Dimension::Opening, Dimension::Bore]
            .iter()
            .any(|dimension| {
                strip_bore_scope(text)
                    .unwrap_or(text)
                    .trim()
                    .trim_start_matches(['把', '将'])
                    .starts_with(dimension.command())
            })
    {
        return named;
    }
    let dimension = match previous.need {
        ClarificationNeed::SourceOpeningValue => Dimension::Opening,
        // Four mounting holes share this parameter. A scalar reply cannot
        // silently inherit either a target or authorization for all four.
        ClarificationNeed::SourceBoreValue | ClarificationNeed::SourceBoreScope => {
            return Err(ClarificationNeed::SourceBoreScope);
        }
        _ => return Err(ClarificationNeed::SourceTargets),
    };
    let original = previous.text.trim().trim_end_matches(['。', '.']);
    // parse() can stop at the first missing value before reading later clauses.
    // Never use that early need to discard another requested change.
    if original.contains(['，', '；', ',', ';'])
        || !original
            .trim_start_matches(['把', '将'])
            .starts_with(dimension.command())
        || parse(original) != Err(previous.need)
    {
        return Err(ClarificationNeed::SourceTargets);
    }
    let value = text
        .trim()
        .trim_end_matches(['。', '.'])
        .strip_suffix("mm")
        .and_then(|value| value.trim().parse::<f64>().ok())
        .filter(|value| dimension.accepts(*value))
        .ok_or(previous.need)?;
    Ok(vec![(dimension, value)])
}

fn parse(text: &str) -> Result<Vec<(Dimension, f64)>, ClarificationNeed> {
    let scoped = strip_bore_scope(text);
    let command = scoped.unwrap_or(text);
    let bore_requested = command.split(['，', '；', ',', ';']).any(|clause| {
        clause
            .trim()
            .trim_start_matches(['把', '将'])
            .starts_with(Dimension::Bore.command())
    });
    // Inspect the whole request before the first tool, including a Bore clause
    // after an Opening clause whose value may itself still be missing.
    if bore_requested && scoped.is_none() {
        return Err(ClarificationNeed::SourceBoreScope);
    }
    let mut values = Vec::new();
    for clause in command
        .trim()
        .trim_end_matches(['。', '.'])
        .split(['，', '；', ',', ';'])
    {
        let clause = clause.trim().trim_start_matches(['把', '将']);
        let (dimension, value) = [Dimension::Opening, Dimension::Bore]
            .iter()
            .find_map(|dim| {
                clause
                    .strip_prefix(dim.command())
                    .map(|value| (*dim, value))
            })
            .ok_or(ClarificationNeed::SourceTargets)?;
        let value = value
            .trim()
            .strip_suffix("mm")
            .and_then(|value| value.trim().parse::<f64>().ok())
            .filter(|value| dimension.accepts(*value))
            .ok_or_else(|| dimension.missing_value())?;
        if values.iter().any(|(existing, _)| *existing == dimension) {
            return Err(ClarificationNeed::SourceTargets);
        }
        values.push((dimension, value));
    }
    if let Some((_, value)) = values
        .iter()
        .find(|(dimension, _)| *dimension == Dimension::Bore)
        && confirmed_bore_radius(text) != Some(*value)
    {
        return Err(ClarificationNeed::SourceBoreScope);
    }
    Ok(values)
}

fn parameter_line(lines: &str, dimension: Dimension) -> Option<(&str, f64)> {
    let body = lines
        .lines()
        .skip_while(|line| line.trim() != "PARAMETERS = {")
        .skip(1);
    let mut candidates = body
        .take_while(|line| line.starts_with([' ', '\t']))
        .filter_map(|line| {
            line.trim_start()
                .strip_prefix(dimension.parameter())
                .map(|value| (line, value))
        });
    let (line, value) = candidates.next()?;
    if candidates.next().is_some() {
        return None;
    }
    let value = value.trim().strip_suffix(',')?.parse::<f64>().ok()?;
    value.is_finite().then_some((line, value))
}

#[cfg(test)]
mod tests {
    use super::*;
    use marker_m1::source_edit::SourceEvidence;
    use serde_json::json;

    fn message(need: ClarificationNeed, text: &str) -> SourceMessage {
        SourceMessage {
            message_id: 2,
            attachments: vec![],
            clarification: Some(SourceMessageClarification {
                attempt_id: "00000000-0000-0000-0000-000000000001".into(),
                need,
                text: text.into(),
            }),
        }
    }

    #[test]
    fn source_read_controls_patch_and_second_action() {
        let mut policy = Offline::new("四个都改，开口半径改为 12 mm，通孔半径改为 1.9 mm");
        assert!(matches!(policy.next(&Observation::Start), Action::List));
        let list = Observation::Listed {
            identity: json!({
                "model_uid":"fan-seat-sample", "part_id":"fan-seat", "version":"b-counterbore",
            }),
            paths: vec![MODEL.into()],
        };
        assert!(matches!(policy.next(&list), Action::Read { .. }));
        let observed = Observation::Read {
            path: MODEL.into(),
            lines: "PARAMETERS = {\n    \"fan_opening_radius\": 14.5,\n}".into(),
        };
        let Action::Patch {
            edit: SourceEdit::Replace { before, after, .. },
            next: 1,
        } = policy.next(&observed)
        else {
            panic!("expected a patch from the observed file");
        };
        assert_eq!(before, "    \"fan_opening_radius\": 14.5,");
        assert_eq!(after, "    \"fan_opening_radius\": 12.0,");
        assert!(matches!(
            policy.next(&Observation::Patched {
                path: MODEL.into(),
                sha256: "a".repeat(64)
            }),
            Action::Read { .. }
        ));
        assert!(matches!(
            policy.next(&observed),
            Action::Ask(ClarificationNeed::SourceLayout)
        ));
    }

    #[test]
    fn ambiguous_or_partial_input_asks_before_touching_source() {
        for (text, expected) in [
            ("开口半径改为 12", ClarificationNeed::SourceOpeningValue),
            (
                "开口半径改为 12 mm；加厚底座",
                ClarificationNeed::SourceTargets,
            ),
            ("通孔半径改为 5 mm", ClarificationNeed::SourceBoreScope),
            (
                "四个都改，通孔半径改为 5 mm",
                ClarificationNeed::SourceBoreValue,
            ),
        ] {
            assert!(matches!(
                Offline::new(text).next(&Observation::Start),
                Action::Ask(need) if need == expected,
            ));
        }
    }

    #[test]
    fn scalar_reply_still_completes_the_central_opening_parameter() {
        let previous = message(ClarificationNeed::SourceOpeningValue, "把开口半径改为 12");
        let mut policy = Offline::with_message("12 mm", Some(&previous));
        let requested = policy.requested.as_ref().unwrap();
        assert_eq!(requested.len(), 1);
        assert_eq!(requested[0].0.parameter(), "\"fan_opening_radius\":");
        assert_eq!(requested[0].1, 12.0);
        assert!(matches!(policy.next(&Observation::Start), Action::List));
    }

    #[test]
    fn scalar_reply_never_drops_another_clause_or_invents_a_target() {
        for (need, original) in [
            (
                ClarificationNeed::SourceOpeningValue,
                "开口半径改为，通孔半径改为 1.9 mm",
            ),
            (
                ClarificationNeed::SourceOpeningValue,
                "通孔半径改为 1.9 mm，开口半径改为",
            ),
            (ClarificationNeed::SourceOpeningValue, "开口半径改为，"),
            (ClarificationNeed::SourceOpeningValue, "通孔半径改为"),
            (ClarificationNeed::SourceOpeningValue, "开口半径改为 12 mm"),
            (ClarificationNeed::SourceTargets, "请修改标注的模型"),
        ] {
            assert!(matches!(
                Offline::with_message("12 mm", Some(&message(need, original)))
                    .next(&Observation::Start),
                Action::Ask(ClarificationNeed::SourceTargets)
            ));
        }
        assert!(matches!(
            Offline::with_message("1.9 mm", None).next(&Observation::Start),
            Action::Ask(ClarificationNeed::SourceTargets)
        ));
    }

    #[test]
    fn invalid_scalar_reply_does_not_start_tools() {
        let previous = message(ClarificationNeed::SourceOpeningValue, "开口半径改为");
        for reply in ["12", "30 mm", "NaN mm", "inf mm", "你好"] {
            assert!(matches!(
                Offline::with_message(reply, Some(&previous)).next(&Observation::Start),
                Action::Ask(ClarificationNeed::SourceOpeningValue)
            ));
        }
        assert!(matches!(
            Offline::with_message("开口半径改为 12 mm", Some(&previous)).next(&Observation::Start),
            Action::List
        ));
    }

    #[test]
    fn old_attachment_identity_cannot_replace_selected_source_identity() {
        let mut saved = message(ClarificationNeed::SourceBoreValue, "通孔半径改为");
        saved.attachments.push(SourceEvidence {
            attachment: json!({
                "id":"old-note", "preview_id":"old-preview",
                "source":{"kind":"annotation", "annotation":{
                    "reference":{"preview_id":"old-preview", "kind":"face", "entity_id":"fan-seat/face-0011"}
                }}
            }),
            source_commit_id: Some("a".repeat(40)),
            cad_identity: Some(json!({
                "model_uid":"fan-seat-sample", "part_id":"fan-seat", "version":"b-counterbore"
            })),
        });
        let mut policy = Offline::with_message("四个都改，通孔半径改为 1.9 mm", Some(&saved));
        assert!(matches!(policy.next(&Observation::Start), Action::List));
        assert!(matches!(
            policy.next(&Observation::Listed {
                identity: json!({"model_uid":"different-model"}),
                paths: vec![MODEL.into()],
            }),
            Action::Ask(ClarificationNeed::SourceLayout)
        ));
        assert_eq!(saved.attachments[0].attachment["preview_id"], "old-preview");
    }

    #[test]
    fn bore_scope_is_required_before_any_source_tool() {
        for text in [
            "通孔半径改为",
            "通孔半径改为 1.9 mm",
            "把通孔半径改为 1.9 mm",
            "开口半径改为 12 mm，通孔半径改为 1.9 mm",
            "开口半径改为，通孔半径改为 1.9 mm",
            "通孔半径改为 1.9 mm；开口半径改为 12 mm",
            "不要四个都改，通孔半径改为 1.9 mm",
            "不是四个都改，通孔半径改为 1.9 mm",
            "\"四个都改\"，通孔半径改为 1.9 mm",
        ] {
            let mut policy = Offline::new(text);
            assert!(
                matches!(
                    policy.next(&Observation::Start),
                    Action::Ask(ClarificationNeed::SourceBoreScope)
                ),
                "{text}"
            );
            assert!(
                policy.restore(1).is_err(),
                "Old checkpoints must not authorize {text}"
            );
        }
    }

    #[test]
    fn scope_is_never_inherited_from_a_previous_message() {
        for (need, original) in [
            (ClarificationNeed::SourceBoreValue, "通孔半径改为"),
            (ClarificationNeed::SourceBoreScope, "通孔半径改为 1.9 mm"),
            (ClarificationNeed::SourceBoreValue, "四个都改，通孔半径改为"),
            (
                ClarificationNeed::SourceBoreValue,
                "四个都改，通孔半径改为 5 mm",
            ),
        ] {
            for reply in ["1.9 mm", "通孔半径改为 1.9 mm", "只改这个", "不要四个都改"]
            {
                let mut policy = Offline::with_message(reply, Some(&message(need, original)));
                assert!(
                    matches!(
                        policy.next(&Observation::Start),
                        Action::Ask(ClarificationNeed::SourceBoreScope)
                    ),
                    "prior={original}, reply={reply}"
                );
                assert!(policy.restore(1).is_err());
            }
        }
    }

    #[test]
    fn scope_phrase_alone_or_conflicting_clauses_do_not_start_tools() {
        let previous = message(ClarificationNeed::SourceBoreScope, "通孔半径改为 1.9 mm");
        for text in [
            "四个都改",
            "四个都改，1.9 mm",
            "四个都改，只改这个，通孔半径改为 1.9 mm",
            "四个都改，通孔半径改为 1.9 mm；不要改其它孔",
            "四个都改，通孔半径改为 1.9 mm，通孔半径改为 2 mm",
        ] {
            assert!(
                matches!(
                    Offline::with_message(text, Some(&previous)).next(&Observation::Start),
                    Action::Ask(_)
                ),
                "{text}"
            );
        }
    }

    #[test]
    fn explicit_current_scope_permits_only_the_observed_shared_parameter_patch() {
        let mut policy = Offline::with_message(
            "四个都改，通孔半径改为 1.9 mm",
            Some(&message(ClarificationNeed::SourceBoreScope, "只改这个")),
        );
        assert!(matches!(policy.next(&Observation::Start), Action::List));
        assert!(matches!(policy.next(&Observation::Listed {
            identity: json!({"model_uid":"fan-seat-sample", "part_id":"fan-seat", "version":"b-counterbore"}),
            paths: vec![MODEL.into()],
        }), Action::Read { .. }));
        let Action::Patch {
            edit:
                SourceEdit::Replace {
                    path,
                    before,
                    after,
                },
            next,
        } = policy.next(&Observation::Read {
            path: MODEL.into(),
            lines: "PARAMETERS = {\n    \"hole_radius\": 1.7,\n}".into(),
        })
        else {
            panic!("Expected the shared parameter from the observed source");
        };
        assert_eq!(path, MODEL);
        assert_eq!(before, "    \"hole_radius\": 1.7,");
        assert_eq!(after, "    \"hole_radius\": 1.9,");
        assert_eq!(next, 1);
    }
}
