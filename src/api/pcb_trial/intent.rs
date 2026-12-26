//! Frozen intent for public fixtures. Keep the original PCB and R1 parsers
//! separate from the opt-in, typed increment proposal.
use crate::store::{Error, Result};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

#[derive(Debug, Clone, Copy, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(super) enum Missing {
    OperandMm,
    Direction,
    MagnitudeMm,
    HarnessInsertionEnvelopeMm,
    MinimumGapMm,
}

#[derive(Default, Debug, Clone, Copy, Deserialize, Serialize, PartialEq)]
pub(super) struct Intent {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(super) selected: Option<super::agent::Scope>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub(super) raise_left: bool,
    negative_x: bool,
    magnitude_mm: Option<f64>,
    public_sweep: bool,
    public_gap: bool,
}

fn invalid() -> Error {
    Error::new(
        422,
        "invalid_pcb_intent",
        "请明确说明装配 X 负方向的总位移或回答当前缺项。",
    )
}
fn unknown_basis() -> Error {
    Error::new(
        422,
        "unknown_clearance_basis",
        "此试算仅支持公开样件的线束插拔包络与最小间隙。",
    )
}

fn number(s: &str, bare: bool) -> Option<f64> {
    let v = s.strip_suffix("mm").or(bare.then_some(s))?;
    let (whole, frac) = v.split_once('.').unwrap_or((v, "0"));
    if !(1..=2).contains(&whole.len())
        || !(1..=2).contains(&frac.len())
        || !whole
            .bytes()
            .chain(frac.bytes())
            .all(|n| n.is_ascii_digit())
    {
        return None;
    }
    v.parse().ok()
}

fn distance(s: &str, bare: bool) -> Result<f64> {
    let n = number(s, bare).ok_or_else(invalid)?;
    if n <= 0.0 || n > 8.0 {
        return Err(Error::new(
            422,
            "outside_driver_range",
            "总位移应大于零且不超过 8 毫米。",
        ));
    }
    Ok(n)
}

fn strip<'a>(s: &'a str, choices: &[&str]) -> Option<&'a str> {
    choices.iter().find_map(|p| s.strip_prefix(p))
}

fn sweep(s: &str) -> Result<()> {
    let s = strip(
        s,
        &[
            "沿装配+x方向",
            "沿装配+x",
            "沿+x方向",
            "沿+x",
            "+x方向",
            "+x",
            "沿装配x轴正方向",
            "沿装配x正方向",
            "沿x正方向",
        ],
    )
    .unwrap_or(s);
    let s = s.trim_start_matches([':', '：', '为', '是', '=']);
    let mut dimensions = s.split(['×', 'x', '*']);
    for expected in [18., 6., 6.] {
        if dimensions.next().and_then(|v| number(v, true)) != Some(expected) {
            return Err(unknown_basis());
        }
    }
    if dimensions.next().is_some() {
        return Err(unknown_basis());
    }
    Ok(())
}

fn clause_text(text: &str) -> Result<String> {
    if text.len() > 1024 {
        return Err(invalid());
    }
    let mut s = String::new();
    for word in text.split_whitespace() {
        if s.ends_with(|c: char| c.is_ascii_digit() || c == '.')
            && word.starts_with(|c: char| c.is_ascii_digit() || c == '.')
        {
            return Err(invalid());
        }
        s.push_str(word);
    }
    Ok(s.to_ascii_lowercase()
        .replace("毫米", "mm")
        .replace('＋', "+")
        .replace('−', "-"))
}

impl Intent {
    pub(super) fn increment(scope: super::agent::Scope, magnitude_mm: Option<f64>) -> Self {
        Self {
            selected: Some(scope),
            magnitude_mm,
            ..Self::default()
        }
    }

    // R1 has one selected driver. A bare number is valid only as the
    // answer to this exact pending increment, never as a new command.
    pub(super) fn height(previous: Option<Self>, text: &str) -> Result<Self> {
        let bad = || {
            Error::new(
                422,
                "invalid_trial_intent",
                "请说明选中左柱的加高量（毫米）。",
            )
        };
        let raw = clause_text(text).map_err(|_| bad())?;
        let raw = raw.trim_end_matches('。');
        let (value, bare) = match previous {
            None => {
                let cmd = raw.strip_prefix('请').unwrap_or(raw);
                let n = strip(
                    cmd,
                    &[
                        "把选中的左方柱加高",
                        "把选中的左柱加高",
                        "加高选中的左柱",
                        "加高",
                    ],
                )
                .ok_or_else(bad)?;
                if n.is_empty() {
                    return Ok(Self {
                        raise_left: true,
                        ..Self::default()
                    });
                }
                (n, false)
            }
            Some(prior) if prior.raise_left && prior.magnitude_mm.is_none() => {
                (raw.strip_prefix("加高").unwrap_or(raw), true)
            }
            Some(prior) if prior.raise_left => (
                strip(raw, &["加高量改成", "加高量改为"]).ok_or_else(bad)?,
                false,
            ),
            _ => return Err(bad()),
        };
        let n = number(value, bare).filter(|n| *n > 0.).ok_or_else(bad)?;
        Ok(Self {
            raise_left: true,
            magnitude_mm: Some(n),
            ..Self::default()
        })
    }

    pub(super) fn magnitude_mm(&self) -> Option<f64> {
        self.magnitude_mm
    }

    // A candidate has an already verified public harness. Screen-relative
    // "left" still supplies no assembly direction. Keep only its distance.
    pub(super) fn parse_candidate(previous: Option<Self>, text: &str) -> Result<Self> {
        let text = clause_text(text)?;
        let text = text.trim_end_matches(['。', '.']);
        let cmd = text.strip_prefix('再').unwrap_or(text);
        // An absolute correction must be a separate root command. Mixing it
        // with an explicit candidate must not turn a total into an increment.
        if cmd.contains("位移") {
            return Err(invalid());
        }
        let mut prior = previous.unwrap_or(Self {
            public_sweep: true,
            public_gap: true,
            ..Self::default()
        });
        if previous.is_none()
            && let Some(v) = strip(cmd, &["向左", "向右", "往左", "往右"])
        {
            let v = strip(v, &["移动", "平移", "移"]).unwrap_or(v);
            prior.magnitude_mm = Some(distance(v, false)?);
            return Ok(prior);
        }
        if previous.is_none() && !cmd.contains('移') {
            return Err(invalid());
        }
        let (intent, correction) = Self::parse(Some(prior), cmd)?;
        if correction {
            return Err(invalid());
        }
        Ok(intent)
    }

    pub(super) fn missing_fields(&self) -> Vec<Missing> {
        if self.raise_left || self.selected.is_some() {
            return if self.magnitude_mm.is_none() {
                vec![Missing::OperandMm]
            } else {
                vec![]
            };
        }
        let mut missing = Vec::new();
        if !self.negative_x {
            missing.push(Missing::Direction);
        }
        if self.magnitude_mm.is_none() {
            missing.push(Missing::MagnitudeMm);
        }
        if !self.public_sweep {
            missing.push(Missing::HarnessInsertionEnvelopeMm);
        }
        if !self.public_gap {
            missing.push(Missing::MinimumGapMm);
        }
        missing
    }

    #[cfg(test)]
    pub(super) fn missing(&self) -> Vec<String> {
        serde_json::from_value(json!(self.missing_fields())).unwrap()
    }

    pub(super) fn question(&self, relative: bool) -> String {
        let fields: Vec<_> = self
            .missing_fields()
            .into_iter()
            .map(|key| match key {
                Missing::OperandMm => "选中左柱的加高量（毫米）",
                Missing::Direction => "装配 X 轴的移动方向",
                Missing::MagnitudeMm if relative => "本次移动距离（毫米）",
                Missing::MagnitudeMm => "总位移（毫米）",
                Missing::HarnessInsertionEnvelopeMm => "线束插拔包络（+X，长×宽×高，毫米）",
                Missing::MinimumGapMm => "最小间隙（毫米）",
            })
            .collect();
        format!("请补充{}。", fields.join("和"))
    }

    pub(super) fn job(&self, request_id: &str, inspection: &Value) -> Result<Value> {
        if self.selected.is_some() {
            if !self.missing_fields().is_empty() {
                return Err(invalid());
            }
            return Ok(json!({"request_id":request_id,"inspection":inspection,
                "expected_old_mm":inspection["driver"]["value_mm"]}));
        }
        if self.raise_left
            && self.missing_fields().is_empty()
            && inspection["driver"]["value_mm"].as_f64() == Some(10.)
        {
            return Ok(
                json!({"request_id":request_id, "inspection":inspection, "expected_old_mm":10.0}),
            );
        }
        if self.raise_left
            || !self.missing_fields().is_empty()
            || inspection["driver"]["value_mm"].as_f64() != Some(20.)
        {
            return Err(invalid());
        }
        Ok(json!({"request_id":request_id, "inspection":inspection,
            "expected_old_mm":inspection["driver"]["value_mm"],
            "delta_x_mm":-self.magnitude_mm.ok_or_else(invalid)?,
            "sweep_size_mm":[18,6,6], "minimum_gap_mm":1}))
    }

    // Boolean is true only for a named correction of an already known move.
    pub(super) fn parse(previous: Option<Self>, text: &str) -> Result<(Self, bool)> {
        let mut intent = previous.unwrap_or_default();
        let mut corrected = false;
        let text = clause_text(text)?;
        let text = text.trim_end_matches(['。', '.']);
        let parts: Vec<_> = text.split(['，', ',', '。', '；', ';', '、']).collect();
        if parts.is_empty() || parts.len() > 4 {
            return Err(invalid());
        }
        let bare = previous.is_some() && parts.len() == 1 && intent.missing_fields().len() == 1;
        for &part in &parts {
            if part.is_empty() {
                return Err(invalid());
            }
            if let Some(v) = strip(
                part,
                &[
                    "总位移改成",
                    "总位移改为",
                    "位移改成",
                    "位移改为",
                    "移动距离改为",
                    "移动距离改成",
                    "改成",
                    "改为",
                ],
            ) {
                if previous.is_none_or(|p| !p.negative_x || p.magnitude_mm.is_none()) || corrected {
                    return Err(invalid());
                }
                intent.magnitude_mm = Some(distance(v, false)?);
                corrected = true;
                continue;
            }
            if let Some(v) = strip(
                part,
                &[
                    "线束插拔包络尺寸",
                    "线束插拔包络",
                    "线束包络",
                    "插拔包络",
                    "包络尺寸",
                    "包络",
                ],
            ) {
                if intent.public_sweep {
                    return Err(invalid());
                }
                sweep(v.trim_start_matches([':', '：', '为', '是', '=']))?;
                intent.public_sweep = true;
                continue;
            }
            if let Some(v) = strip(part, &["最小间隙", "最小净距"]) {
                if intent.public_gap {
                    return Err(invalid());
                }
                if number(v.trim_start_matches([':', '：', '为', '是', '=']), true) != Some(1.) {
                    return Err(unknown_basis());
                }
                intent.public_gap = true;
                continue;
            }
            if bare && !intent.public_sweep && part.contains(['×', 'x', '*']) {
                sweep(part)?;
                intent.public_sweep = true;
                continue;
            }
            if bare && let Some(n) = number(part, true) {
                if !intent.public_gap {
                    if n != 1. {
                        return Err(unknown_basis());
                    }
                    intent.public_gap = true;
                } else if intent.magnitude_mm.is_none() {
                    intent.magnitude_mm = Some(distance(part, true)?);
                } else {
                    return Err(invalid());
                }
                continue;
            }
            // No arbitrary substring matches or implicit change of direction.
            let part = part.strip_prefix('请').unwrap_or(part);
            let cmd = strip(
                part,
                &[
                    "把选中的控制板",
                    "将选中的控制板",
                    "把整块控制板",
                    "将整块控制板",
                    "把控制板",
                    "将控制板",
                    "选中的控制板",
                    "控制板",
                ],
            )
            .unwrap_or(part);
            let cmd = strip(cmd, &["沿装配", "沿", "装配"]).unwrap_or(cmd);
            let directed = strip(
                cmd,
                &["x轴负方向", "x负方向", "x轴负向", "x负向", "-x方向", "-x"],
            );
            let movement = if let Some(tail) = directed {
                if intent.negative_x {
                    return Err(invalid());
                }
                intent.negative_x = true;
                tail
            } else if previous.is_some() && !intent.negative_x && matches!(cmd, "负方向" | "负向")
            {
                intent.negative_x = true;
                ""
            } else {
                strip(cmd, &["x轴方向", "x方向", "x轴", "x"]).unwrap_or(cmd)
            };
            if movement.is_empty() && directed.is_none() && !intent.negative_x {
                return Err(invalid());
            }
            if !movement.is_empty() {
                let v = strip(movement, &["移动", "平移", "总位移", "位移", "移"])
                    .ok_or_else(invalid)?;
                if !v.is_empty() {
                    if intent.magnitude_mm.is_some() {
                        return Err(invalid());
                    }
                    intent.magnitude_mm = Some(distance(v, false)?);
                }
            }
        }
        if previous.is_none() && !text.contains("移动") && !text.contains("平移") {
            return Err(invalid());
        }
        if previous == Some(intent) {
            return Err(invalid());
        }
        Ok((intent, corrected))
    }
}
