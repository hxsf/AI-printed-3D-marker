//! Model-chosen root producers. A tool call describes dimensions only. The
//! attempt, session, installed executable and archive IDs never come from it.
use super::initial::{self, InitialPlan};
use crate::{
    rect_pocket::dimensions::{Dimensions, FIELDS},
    source_project::provider_mm,
};
use serde::Deserialize;
use serde_json::{Value, json, value::RawValue};
use std::collections::BTreeMap;

const WASHER: &str = "create_square_washer";
const PLATE: &str = "create_pocket_plate";
const INVALID: &str = "模型返回了无效的建模工具或参数";
const EVIDENCE: &str = "模型尺寸与本次输入不符，请用毫米写明需要的尺寸";
const WASHER_FIELDS: [(&str, &str); 3] = [
    ("side_mm", "边长"),
    ("thickness_mm", "厚度"),
    ("hole_diameter_mm", "孔径"),
];

#[derive(Deserialize)]
#[serde(untagged, deny_unknown_fields)]
pub(super) enum Wire {
    Call { tool: String, arguments: String },
    Reply { reply: String },
}

pub(super) enum Choice {
    Call(&'static str, InitialPlan),
    Reply(String),
}

// Only an explicitly corrected, previously bound measurement may be proposed
// again. It still has to be returned by the model and match the user's text.
pub(super) fn bind_answer(input: &mut Value, prior: &Value) {
    input["clarification"] =
        json!({"tool":prior["tool"],"known_mm":prior["known_mm"],"missing":prior["missing"]});
    if prior["tool"] == WASHER
        && let Ok(stated) = initial::stated(input)
    {
        for (key, _) in WASHER_FIELDS {
            if prior["known_mm"][key].is_number()
                && prior["known_mm"][key] != stated[key]
                && let Some(fields) = input["clarification"]["missing"].as_array_mut()
            {
                fields.push(json!(key));
            }
        }
    }
}

// Cross-check copied magnitudes independently of sentence templates.
pub(super) fn numbers(text: &str) -> Vec<i64> {
    let mut numbers = Vec::new();
    let mut rest = text;
    while let Some(start) = rest.find(|c: char| c.is_ascii_digit()) {
        let tail = &rest[start..];
        let len = tail
            .bytes()
            .take_while(|c| c.is_ascii_digit() || *c == b'.')
            .count();
        let raw = tail[..len].trim_end_matches('.');
        if !rest[..start].ends_with(['-', '−', '.'])
            && let Some(n) = provider_mm(raw)
        {
            numbers.push((n * 100.).round() as i64);
        }
        rest = &tail[len..];
    }
    numbers
}

pub(super) fn resolve(raw: &[u8], input: &Value) -> Result<Choice, &'static str> {
    let (name, args) = match serde_json::from_slice(raw).map_err(|_| INVALID)? {
        Wire::Reply { reply } if !reply.trim().is_empty() => return Ok(Choice::Reply(reply)),
        Wire::Call { tool, arguments } => (tool, arguments),
        _ => return Err(INVALID),
    };
    let (tool, fields): (&'static str, &[(&str, &str)]) = match name.as_str() {
        PLATE => (PLATE, &FIELDS),
        WASHER => (WASHER, &WASHER_FIELDS),
        _ => return Err(INVALID),
    };
    let prior = &input["clarification"];
    if !prior.is_null() && prior["tool"] != tool {
        return Err(INVALID);
    }
    // Duplicate keys are rejected by the transport before forwarding the
    // original tokens. Never round a model-supplied fraction to fit the tool.
    let mut supplied: BTreeMap<String, Box<RawValue>> =
        serde_json::from_str(&args).map_err(|_| INVALID)?;
    let mut known = if prior.is_null() {
        json!({})
    } else {
        prior["known_mm"].clone()
    };
    let plate_dimensions = |values: &Value| {
        Dimensions(FIELDS.map(|(k, _)| values[k].as_f64().map(|mm| (mm * 100.).round() as i64)))
    };
    let text = input["text"].as_str().ok_or(INVALID)?;
    let mut evidence = numbers(text);
    let mut proposed = 0;
    for &(field, _) in fields {
        if known.get(field).is_some()
            && !prior["missing"]
                .as_array()
                .is_some_and(|fields| fields.iter().any(|key| key == field))
        {
            continue;
        }
        let raw = supplied.remove(field).ok_or(INVALID)?;
        if raw.get() == "null" {
            continue;
        }
        let mm = provider_mm(raw.get()).ok_or(EVIDENCE)?;
        let n = (mm * 100.).round() as i64;
        let at = evidence
            .iter()
            .position(|value| *value == n)
            .ok_or(EVIDENCE)?;
        evidence.swap_remove(at);
        known[field] = json!(mm);
        proposed += 1;
    }
    if !supplied.is_empty() {
        return Err(INVALID);
    }
    // The labelled parser can also account for repeated stock dimensions
    // (e.g. 40×40×4) and explicit corrections. Reject transposed values.
    let mut matched = false;
    if tool == WASHER
        && let Ok(stated) = initial::stated(input)
    {
        if WASHER_FIELDS
            .iter()
            .any(|(key, _)| stated[*key] != known[*key])
        {
            return Err(initial::MISMATCH);
        }
        matched = true;
    }
    if (!matched && !evidence.is_empty()) || (!prior.is_null() && proposed == 0) {
        return Err(EVIDENCE);
    }
    if !prior.is_null()
        && prior["missing"].as_array().is_some_and(|a| a.len() > 1)
        && text.trim().starts_with(|c: char| c.is_ascii_digit())
        && proposed == 1
    {
        return Err("请注明该数值对应的尺寸");
    }

    let mut plan = if tool == WASHER {
        initial::washer_arguments(&known).map_err(|_| "尺寸不符合方垫片约束")?
    } else {
        let dims = plate_dimensions(&known);
        dims.validate()
            .map_err(|_| "请核对盲槽板尺寸，四边至少留 1 mm，底厚须大于 1 mm")?;
        let previous = prior.get("known_mm").map(plate_dimensions);
        if let Ok(explicit) = Dimensions::parse(text, previous)
            && explicit != dims
        {
            return Err(EVIDENCE);
        }
        match dims.binding().map_err(|_| INVALID)? {
            Some(binding) => InitialPlan::Pocket(binding),
            None => InitialPlan::Ask {
                known: Value::Null,
                missing: dims.pending(),
                question: format!(
                    "请补充{}（毫米）。",
                    dims.missing()
                        .into_iter()
                        .map(|i| FIELDS[i].1)
                        .collect::<Vec<_>>()
                        .join("、")
                ),
            },
        }
    };
    if let InitialPlan::Ask {
        known: retained, ..
    } = &mut plan
    {
        *retained = known;
    }
    Ok(Choice::Call(tool, plan))
}
