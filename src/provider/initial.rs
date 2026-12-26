//! Shared evidence for the first square washer. The local recipe consumes
//! whole requests and can ask for missing dimensions, but never invents them.
use crate::{
    source_project::{ProjectDimensions, provider_mm},
    store::Error,
};
use serde_json::Value;

const UNCLEAR: &str = "无法逐项核对尺寸，请在一条消息中写明方垫片边长、厚度和中心通孔直径（mm）";
pub(super) const MISMATCH: &str =
    "模型尺寸与消息不一致，请重新写明方垫片边长、厚度和中心通孔直径（mm）";
const WASHER: &[&str] = &["方垫片", "方形垫片", "正方形垫片"];
const BORE: &[&str] = &["通孔", "圆孔", "孔"];
const DIAMETER: &[&str] = &["孔径", "直径", "ø", "φ", "⌀"];
const BORE_DIAMETER: &[&str] = &["中心孔径", "中心孔直径", "中心通孔直径", "通孔直径"];
const THROUGH_USE: &[&str] = &[
    "仅供螺丝穿过",
    "只供螺丝穿过",
    "只让螺丝穿过",
    "螺丝只穿过",
    "只穿过",
    "仅穿过",
];

#[derive(Default, serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct Dimensions {
    #[serde(rename = "side_mm")]
    side: Option<f64>,
    #[serde(rename = "thickness_mm")]
    thickness: Option<f64>,
    #[serde(rename = "hole_diameter_mm")]
    diameter: Option<f64>,
}

pub(crate) enum InitialPlan {
    Ask {
        known: Value,
        missing: Vec<&'static str>,
        question: String,
    },
    Create(ProjectDimensions),
    Pocket(crate::rect_pocket::Binding),
}

pub(crate) fn local_plan(text: &str, known: Option<&Value>) -> crate::store::Result<InitialPlan> {
    let unsupported = || {
        Error::new(
            422,
            "unsupported_local_initial",
            "本地首件只支持方垫片和一个中心通孔。请用毫米明确给出边长、厚度和孔径。",
        )
    };
    if text.len() > 2048 {
        return Err(unsupported());
    }
    // Only a previously admitted local question supplies context. A bound
    // answer must actually resolve at least one of the remaining dimensions.
    let mut dims: Dimensions = known
        .cloned()
        .map(serde_json::from_value)
        .transpose()?
        .unwrap_or_default();
    let known_count = |d: &Dimensions| {
        [d.side, d.thickness, d.diameter]
            .into_iter()
            .flatten()
            .count()
    };
    let previous = known_count(&dims);
    dims.read_input(text, known.is_some(), true)
        .ok_or_else(unsupported)?;
    if known.is_some() && known_count(&dims) <= previous {
        return Err(unsupported());
    }
    washer_plan(dims)
}

pub(super) fn washer_arguments(values: &Value) -> crate::store::Result<InitialPlan> {
    washer_plan(serde_json::from_value(values.clone())?)
}

fn washer_plan(dims: Dimensions) -> crate::store::Result<InitialPlan> {
    let mut missing = Vec::new();
    let mut names = Vec::new();
    for (value, key, label) in [
        (dims.side, "side_mm", "边长"),
        (dims.thickness, "thickness_mm", "厚度"),
        (dims.diameter, "hole_diameter_mm", "中心通孔的孔径"),
    ] {
        if value.is_none() {
            missing.push(key);
            names.push(label);
        }
    }
    if missing.is_empty() {
        let mut dimensions: ProjectDimensions =
            serde_json::from_str(&serde_json::to_string(&dims)?)?;
        dimensions.trim_fractional_zeros()?;
        dimensions.goal()?;
        return Ok(InitialPlan::Create(dimensions));
    }
    // Reject impossible partials before asking. provider_mm has already
    // checked each token at exact hundredths precision.
    if dims.side.is_some_and(|v| !(10.0..=200.0).contains(&v))
        || dims.thickness.is_some_and(|v| !(1.0..=30.0).contains(&v))
        || dims.diameter.is_some_and(|v| !(2.0..=196.0).contains(&v))
        || dims
            .side
            .zip(dims.diameter)
            .is_some_and(|(s, d)| (s * 100.0).round() < (d * 100.0).round() + 400.0)
    {
        return Err(Error::new(
            422,
            "source_project_dimensions",
            "边长应为 10–200 毫米，厚度 1–30 毫米，孔径至少 2 毫米且比边长小至少 4 毫米。",
        ));
    }
    Ok(InitialPlan::Ask {
        known: serde_json::to_value(dims)?,
        question: format!("请补充{}（毫米）。", names.join("、")),
        missing,
    })
}

// Read any unambiguous labels as a cross-check, never to choose a tool.
// The live tool path has compact bound numbers rather than previous text.
pub(super) fn stated(input: &Value) -> Result<Value, &'static str> {
    let mut dims = Dimensions::default();
    let prior = &input["clarification"];
    if let Some(known) = prior.get("known_mm") {
        dims = serde_json::from_value(known.clone()).map_err(|_| UNCLEAR)?;
    } else if !prior.is_null() {
        let earlier = prior.get("earlier_text");
        if let Some(first) = earlier {
            dims.read(first.as_str().ok_or(UNCLEAR)?, false)
                .ok_or(UNCLEAR)?;
        }
        dims.read(prior["text"].as_str().ok_or(UNCLEAR)?, earlier.is_some())
            .ok_or(UNCLEAR)?;
    }
    let current = input["text"].as_str().ok_or(UNCLEAR)?;
    if !current.bytes().any(|c| c.is_ascii_digit()) {
        return Err(UNCLEAR);
    }
    dims.read(current, !prior.is_null()).ok_or(UNCLEAR)?;
    serde_json::to_value(dims).map_err(|_| UNCLEAR)
}

#[cfg(test)]
fn verify(input: &Value, reported: &Value) -> Result<(), &'static str> {
    let stated = stated(input)?;
    // Both sides have passed the same exact hundredths parser before comparison.
    for field in ["side_mm", "thickness_mm", "hole_diameter_mm"] {
        if reported[field].as_f64() != Some(stated[field].as_f64().ok_or(UNCLEAR)?) {
            return Err(MISMATCH);
        }
    }
    Ok(())
}

fn take(rest: &mut &str, words: &[&str]) -> bool {
    if let Some(tail) = words.iter().find_map(|word| rest.strip_prefix(word)) {
        *rest = tail.trim_start();
        true
    } else {
        false
    }
}

fn mm(rest: &mut &str) -> Option<f64> {
    let end = rest
        .find(|c: char| !c.is_ascii_digit() && c != '.')
        .unwrap_or(rest.len());
    let value = provider_mm(&rest[..end])?;
    *rest = rest[end..].trim_start();
    take(rest, &["毫米", "mm"]);
    Some(value)
}

fn record(field: &mut Option<f64>, value: f64) -> Option<()> {
    if field.is_some_and(|old| old != value) {
        return None;
    }
    *field = Some(value);
    Some(())
}

impl Dimensions {
    fn read(&mut self, text: &str, bound: bool) -> Option<()> {
        self.read_input(text, bound, false)
    }

    fn read_input(&mut self, text: &str, bound: bool, local: bool) -> Option<()> {
        let text = text.trim().trim_end_matches('。').trim_end().to_lowercase();
        let mut rest = text.as_str();

        // The fixed question names all three fields. Only the preceding
        // verified turns can make a stand-alone answer unambiguous.
        let mut answer = rest;
        if bound
            && let Some(value) = mm(&mut answer)
            && answer.is_empty()
        {
            let mut missing = [&mut self.side, &mut self.thickness, &mut self.diameter]
                .into_iter()
                .filter(|field| field.is_none());
            let field = missing.next()?;
            if missing.next().is_some() {
                return None;
            }
            return record(field, value);
        }

        // A workbench project label may precede a complete request.
        if let Some((label, request)) = rest.split_once('·')
            && (label.trim() == "重新建模"
                || label.trim().strip_prefix("项目").is_some_and(|name| {
                    name.trim().chars().count() == 1 && name.trim().chars().all(char::is_alphabetic)
                }))
        {
            rest = request.trim_start();
        }
        take(&mut rest, &["请"]);
        take(&mut rest, &["帮我", "给我"]);
        take(&mut rest, &["做", "制作", "生成", "设计", "我要"]);
        take(&mut rest, &["一个", "个", "一块", "一片"]);

        // Collect this turn separately. A correction can replace a value
        // from a bound earlier turn, never resolve a conflict in this one.
        let mut turn = Self::default();
        let mut corrected = false;
        let mut named_bore = false;
        let mut named_washer = false;
        while !rest.is_empty() {
            if take(&mut rest, WASHER) {
                if local && named_washer {
                    return None;
                }
                named_washer = true;
                continue;
            }
            if take(&mut rest, &["，", ",", "、", "；", ";", "：", ":"])
                || take(&mut rest, &["的", "带", "中心", "中间"])
                || (bound && take(&mut rest, THROUGH_USE))
            {
                continue;
            }
            let directed = bound && take(&mut rest, &["把", "将"]);
            let (field, prior) = if take(&mut rest, &["边长"]) {
                (&mut turn.side, &mut self.side)
            } else if take(&mut rest, &["厚度", "厚"]) {
                (&mut turn.thickness, &mut self.thickness)
            } else if take(&mut rest, DIAMETER) || (directed && take(&mut rest, BORE_DIAMETER)) {
                (&mut turn.diameter, &mut self.diameter)
            } else if directed {
                return None;
            } else if take(&mut rest, BORE) {
                if local && named_bore {
                    return None;
                }
                named_bore = true;
                if !rest.starts_with(|c: char| c.is_ascii_digit()) {
                    continue;
                }
                (&mut turn.diameter, &mut self.diameter)
            } else if take(&mut rest, &["开"]) {
                take(&mut rest, &["一个", "个"]);
                if local {
                    // “中心开通孔” names the feature but leaves its diameter open.
                    if rest.starts_with("通孔") || rest.starts_with("圆孔") {
                        continue;
                    }
                    if named_bore {
                        return None;
                    }
                    named_bore = true;
                }
                if take(&mut rest, DIAMETER) {
                    take(&mut rest, &["为", "是"]);
                }
                record(&mut turn.diameter, mm(&mut rest)?)?;
                take(&mut rest, &["的"]);
                take(&mut rest, BORE).then_some(())?;
                continue;
            } else {
                // Square stock notation, e.g. 40×40×4 mm. Both sides must agree.
                let side = mm(&mut rest)?;
                take(&mut rest, &["×", "x"]).then_some(())?;
                record(&mut turn.side, side)?;
                record(&mut turn.side, mm(&mut rest)?)?;
                if take(&mut rest, &["×", "x"]) {
                    record(&mut turn.thickness, mm(&mut rest)?)?;
                }
                continue;
            };
            if bound && take(&mut rest, &["改成", "改为"]) {
                if corrected || field.is_some() || prior.is_none() {
                    return None;
                }
                corrected = true;
                *prior = None;
            } else if directed {
                return None;
            } else {
                take(&mut rest, &["是", "为", "=", "：", ":"]);
            }
            record(field, mm(&mut rest)?)?;
        }
        if local && !bound && !named_washer {
            return None;
        }
        for (prior, field) in [
            (&mut self.side, turn.side),
            (&mut self.thickness, turn.thickness),
            (&mut self.diameter, turn.diameter),
        ] {
            if let Some(value) = field {
                record(prior, value)?;
            }
        }
        Some(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn check(text: &str, prior: Value) -> Result<(), &'static str> {
        verify(
            &json!({"text":text, "clarification":prior}),
            &json!({"side_mm":40, "thickness_mm":4, "hole_diameter_mm":8}),
        )
    }

    #[test]
    fn local_initial_requires_one_named_washer_and_only_consumes_unambiguous_dimensions() {
        for text in [
            "边长40厚4孔径8",
            "圆垫片边长40厚4孔径8",
            "方垫片边长40厚4孔径8，方垫片边长40厚4孔径8",
            "方垫片边长40厚4孔径8另加圆角",
            "方垫片边长40厚4开8毫米通孔开8毫米通孔",
            "方垫片边长40厚4开M8螺纹孔",
            "方垫片边长40厚4孔径8.001",
            "方垫片边长40厚4孔径8，孔径9",
            "方垫片边长9厚4",
            "方垫片边长40孔径37",
            "方垫片边长40厚4孔径8;print(1)",
        ] {
            assert!(local_plan(text, None).is_err(), "{text}");
        }
        let InitialPlan::Ask { known, .. } = local_plan("方垫片边长40毫米", None).unwrap()
        else {
            panic!()
        };
        assert!(local_plan("8毫米", Some(&known)).is_err());
        let InitialPlan::Ask { known, missing, .. } =
            local_plan("厚度4毫米", Some(&known)).unwrap()
        else {
            panic!()
        };
        assert_eq!(missing, ["hole_diameter_mm"]);
        assert!(local_plan("仅供螺丝穿过", Some(&known)).is_err());
        for plan in [
            local_plan("8.25mm", Some(&known)),
            local_plan("方垫片 40×40×4 mm 中心开8.25毫米通孔", None),
        ] {
            let InitialPlan::Create(dimensions) = plan.unwrap() else {
                panic!()
            };
            assert_eq!(
                serde_json::to_value(dimensions.goal().unwrap()).unwrap()["hole_diameter_mm"],
                8.25
            );
        }
    }

    #[test]
    fn labelled_mm_and_square_stock() {
        for text in [
            "做个边长40毫米、厚4毫米、中心开8毫米通孔的方垫片",
            "请帮我做一个方形垫片，边长为40，厚度4.00，中心开一个直径为8毫米的通孔。",
            "方垫片，中心通孔 Ø8 MM，厚 4，边长 40.000",
            "项目 A · 做一个 40×40×4 mm 方垫片，孔径 8 mm",
            "重新建模 · 做一个 40 x 40 mm 厚4 mm 的方垫片，孔径8mm",
        ] {
            assert_eq!(check(text, Value::Null), Ok(()), "{text}");
        }
    }

    #[test]
    fn no_partial_numbers_offsets_or_unbound_values() {
        for text in [
            "方垫片，边长40，厚4，给M8螺丝用",
            "方垫片 40 4 8 mm",
            "方垫片边长40厚4孔径8.000000000000000001",
            "方垫片边长40厚4孔径8e0",
            "方垫片边长40厚4孔径+8",
            "方垫片边长40厚4孔径-8",
            "方垫片边长40厚4孔径约8",
            "方垫片边长40厚4孔径8至9",
            "方垫片边长40厚4孔径8，另加1mm",
            "方垫片边长40厚4孔径8，厚5",
            "方垫片边长40厚4孔径8cm",
            "方垫片边长40厚4，8毫米",
        ] {
            assert_eq!(check(text, Value::Null), Err(UNCLEAR), "{text}");
        }
    }

    #[test]
    fn bind_numbers_only_to_the_single_missing_dimension_at_that_turn() {
        for (text, prior) in [
            ("40", json!({"text":"厚4孔径8的方垫片"})),
            ("4.0 mm", json!({"text":"边长40孔径8的方垫片"})),
            ("8毫米", json!({"earlier_text":"方垫片边长40","text":"厚4"})),
        ] {
            assert_eq!(check(text, prior), Ok(()));
        }
        let prior = json!({"earlier_text":"方垫片边长40","text":"厚4"});
        assert_eq!(check("9", prior.clone()), Err(MISMATCH));
        assert_eq!(check("厚5，孔径8", prior), Err(UNCLEAR));
        for prior in [
            json!({"text":"方垫片边长40", "question":"厚4孔径8"}),
            json!({"text":"方垫片边长40厚4孔径8"}),
            json!({"earlier_text":"方垫片边长40","text":"4"}),
        ] {
            assert_eq!(check("8", prior), Err(UNCLEAR));
        }
    }

    #[test]
    fn bound_correction_replaces_only_the_named_earlier_dimension() {
        for (prior, reply) in [
            (
                json!({"text":"方垫片边长40厚5"}),
                "厚度改成4毫米，孔径8毫米",
            ),
            (json!({"text":"方垫片边长41厚4"}), "孔径8，边长改为40mm"),
            (
                json!({"text":"方垫片边长40孔径9"}),
                "将中心孔直径改成8毫米，厚4",
            ),
            (
                json!({"earlier_text":"方垫片40×40×5mm","text":"把厚度改为4毫米"}),
                "8",
            ),
            (
                json!({"earlier_text":"方垫片边长40","text":"厚5"}),
                "厚改为4，中心开8毫米通孔",
            ),
        ] {
            assert_eq!(check(reply, prior), Ok(()), "{reply}");
        }
        let prior = json!({"text":"方垫片边长40毫米，厚4毫米"});
        assert_eq!(check("厚度改成5毫米，孔径8毫米", prior), Err(MISMATCH));
    }

    #[test]
    fn corrections_do_not_relax_conflicts_or_supply_missing_evidence() {
        let prior = json!({"text":"方垫片边长40，厚5"});
        for text in [
            "厚度4，孔径8",
            "厚度改成4，孔径改成8",
            "厚5，厚度改为4，孔径8",
            "厚度改为4，厚度改为4，孔径8",
            "厚度改为4，40×40×5，孔径8",
            "厚度改为4或5，孔径8",
            "厚度改为+4，孔径8",
            "厚度改为4cm，孔径8",
            "厚度改成4.001，孔径8",
            "改为4，孔径8",
            "厚度改为4",
        ] {
            assert_eq!(check(text, prior.clone()), Err(UNCLEAR), "{text}");
        }
        for (first, reply) in [
            ("方垫片边长41厚5", "边长改为40，厚度改为4，孔径8"),
            ("方垫片边长40厚5厚6", "厚改为4，孔径8"),
            ("方垫片边长40厚4", "孔径改成8"),
        ] {
            assert_eq!(check(reply, json!({"text":first})), Err(UNCLEAR), "{reply}");
        }
        assert_eq!(
            check("方垫片边长40，厚度改成4，孔径8", Value::Null),
            Err(UNCLEAR)
        );
    }

    #[test]
    fn only_an_explicit_pass_through_answer_is_compatible() {
        let prior = json!({"text":"方垫片边长40毫米，厚4毫米"});
        for text in [
            "仅供螺丝穿过，孔径8毫米",
            "只穿过，中心开8毫米通孔",
            "孔径8，螺丝只穿过",
        ] {
            assert_eq!(check(text, prior.clone()), Ok(()), "{text}");
        }
        for text in [
            "仅供螺丝穿过",
            "仅供M8螺丝穿过",
            "仅供螺丝穿过，孔径8毫米或9毫米",
            "不只穿过，孔径8",
            "与螺纹配合，孔径8",
            "只穿过，孔径8，另攻螺纹",
            "仅供螺丝穿过，孔径8，厚5",
        ] {
            assert_eq!(check(text, prior.clone()), Err(UNCLEAR), "{text}");
        }
        assert_eq!(
            check("方垫片边长40厚4，仅供螺丝穿过，孔径8", Value::Null),
            Err(UNCLEAR)
        );
    }
}
