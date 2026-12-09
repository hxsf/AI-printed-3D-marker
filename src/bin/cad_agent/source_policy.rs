//! Replaceable offline decision policy for two explicit public fan-seat dimensions.
use super::source_loop::{Action, Observation};
use marker_m1::{contract::ClarificationNeed, source_edit::SourceEdit};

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

fn parse(text: &str) -> Result<Vec<(Dimension, f64)>, ClarificationNeed> {
    let mut values = Vec::new();
    for clause in text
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
    use serde_json::json;

    #[test]
    fn source_read_controls_patch_and_second_action() {
        let mut policy = Offline::new("开口半径改为 12 mm，通孔半径改为 1.9 mm");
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
            ("通孔半径改为 5 mm", ClarificationNeed::SourceBoreValue),
        ] {
            assert!(matches!(
                Offline::new(text).next(&Observation::Start),
                Action::Ask(need) if need == expected,
            ));
        }
    }
}
