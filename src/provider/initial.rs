//! Evidence for an online first washer only. Consume a small set of complete
//! millimetre expressions. Unrecognised text is never a source of defaults.
use crate::source_project::provider_mm;
use serde_json::Value;

const UNCLEAR: &str = "无法逐项核对尺寸，请在一条消息中写明方垫片边长、厚度和中心通孔直径（mm）";
const MISMATCH: &str = "模型尺寸与消息不一致，请重新写明方垫片边长、厚度和中心通孔直径（mm）";
const WASHER: &[&str] = &["方垫片", "方形垫片", "正方形垫片"];
const BORE: &[&str] = &["通孔", "圆孔", "孔"];
const DIAMETER: &[&str] = &["孔径", "直径", "ø", "φ", "⌀"];

#[derive(Default)]
struct Dimensions {
    side: Option<f64>,
    thickness: Option<f64>,
    diameter: Option<f64>,
}

pub(super) fn verify(input: &Value, reported: &Value) -> Result<(), &'static str> {
    let mut dims = Dimensions::default();
    let prior = &input["clarification"];
    if !prior.is_null() {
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
    // Both sides have passed the same exact hundredths parser before comparison.
    for (field, value) in [
        ("side_mm", dims.side),
        ("thickness_mm", dims.thickness),
        ("hole_diameter_mm", dims.diameter),
    ] {
        if reported[field].as_f64() != Some(value.ok_or(UNCLEAR)?) {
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
        while !rest.is_empty() {
            if take(&mut rest, &["，", ",", "、", "；", ";", "：", ":"])
                || take(&mut rest, &["的", "带", "中心", "中间"])
                || take(&mut rest, WASHER)
            {
                continue;
            }
            let field = if take(&mut rest, &["边长"]) {
                &mut self.side
            } else if take(&mut rest, &["厚度", "厚"]) {
                &mut self.thickness
            } else if take(&mut rest, DIAMETER) {
                &mut self.diameter
            } else if take(&mut rest, BORE) {
                if !rest.starts_with(|c: char| c.is_ascii_digit()) {
                    continue;
                }
                &mut self.diameter
            } else if take(&mut rest, &["开"]) {
                take(&mut rest, &["一个", "个"]);
                if take(&mut rest, DIAMETER) {
                    take(&mut rest, &["为", "是"]);
                }
                record(&mut self.diameter, mm(&mut rest)?)?;
                take(&mut rest, &["的"]);
                take(&mut rest, BORE).then_some(())?;
                continue;
            } else {
                // Square stock notation, e.g. 40×40×4 mm. Both sides must agree.
                let side = mm(&mut rest)?;
                take(&mut rest, &["×", "x"]).then_some(())?;
                record(&mut self.side, side)?;
                record(&mut self.side, mm(&mut rest)?)?;
                if take(&mut rest, &["×", "x"]) {
                    record(&mut self.thickness, mm(&mut rest)?)?;
                }
                continue;
            };
            take(&mut rest, &["是", "为", "=", "：", ":"]);
            record(field, mm(&mut rest)?)?;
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
}
