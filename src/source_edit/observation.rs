//! Small projections of the same frozen index used to resolve picks. Inventory
//! numbers are local to this revision; they never become a write target.
use super::{Picks, bounds, part_bounds};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeMap;

#[derive(Serialize, Deserialize)]
pub(super) struct Inventory {
    model: Value,
    details: Vec<Value>,
}

// Only transfer known numeric fields. Dimensions follow global CAD X/Y/Z,
// not an oriented box or the feature's local Length/Width/Height.
fn envelope(out: &mut Value, bbox: &Value) {
    let (Ok(lo), Ok(hi)) = (
        serde_json::from_value::<[f64; 3]>(bbox["min"].clone()),
        serde_json::from_value::<[f64; 3]>(bbox["max"].clone()),
    ) else {
        return;
    };
    let size = [0, 1, 2].map(|i| hi[i] - lo[i]);
    if size.iter().all(|n| n.is_finite() && *n >= 0.) {
        out["bbox_mm"] = json!({"min":lo,"max":hi});
        out["size_mm"] = json!(size);
    }
}

fn count(index: &Value, collection: &str, name: &str) -> Value {
    let mut types = BTreeMap::<&str, usize>::new();
    for row in index[collection].as_array().into_iter().flatten() {
        if row["reference"]["part_id"] == name {
            let kind = row["description"]["geometry_type"]
                .as_str()
                .filter(|s| s.len() <= 32 && s.bytes().all(|b| b.is_ascii_uppercase() || b == b'_'))
                .unwrap_or("OTHER");
            *types.entry(kind).or_default() += 1;
        }
    }
    json!(types)
}

impl Inventory {
    pub(super) fn new(index: &Value, manifest: &Value, names: &[String]) -> Self {
        let imported = manifest["source"]["kind"] == "frozen_fcstd";
        let params = &manifest["parameters"];
        let mut summaries = Vec::with_capacity(names.len());
        let mut details = Vec::with_capacity(names.len());
        for (i, name) in names.iter().enumerate() {
            let mut summary = json!({"part":i+1,"name":name});
            if imported
                && let Some(label) = params["part_labels"][name].as_str().filter(|s| {
                    *s != name.as_str()
                        && s.chars().count() <= 100
                        && !s.chars().any(char::is_control)
                })
            {
                summary["label"] = json!(label);
            }
            let native = if names.len() == 1 {
                &manifest["native"]
            } else {
                &manifest["native"]["parts"][i]
            };
            if let Some(tip) = native["tip"]
                .as_str()
                .filter(|s| *s != name.as_str() && s.len() <= 100)
            {
                summary["final_object"] = json!(tip);
            }
            let mut detail = summary.clone();
            if let Some(box_mm) = part_bounds(index, name) {
                envelope(&mut detail, &box_mm);
            }
            let volume = if names.len() == 1 {
                &manifest["volume_mm3"]
            } else {
                &native["volume_mm3"]
            };
            if let Some(v) = volume.as_f64() {
                detail["volume_mm3"] = json!(v);
            }
            detail["face_types"] = count(index, "faces", name);
            detail["edge_types"] = count(index, "edges", name);
            summaries.push(summary);
            details.push(detail);
        }
        // Describe supported changes, not permission for this turn. Actual
        // edit tools are still conditional on a fresh, host-bound selection.
        let scope = if imported {
            if params["boxes"].is_object() {
                "one picked box dimension on a copy"
            } else {
                "read only"
            }
        } else if names.len() > 1 {
            "source patch on one picked part"
        } else {
            "source patch"
        };
        let mut model = json!({"part_count":names.len(),"parts":summaries,
            "axes":"global CAD XYZ","edit_scope":scope,
            "face_count":index["faces"].as_array().map(Vec::len),
            "edge_count":index["edges"].as_array().map(Vec::len)});
        envelope(&mut model, &manifest["bbox_mm"]);
        if model.get("bbox_mm").is_none()
            && let Some(bbox) = index["faces"]
                .as_array()
                .and_then(|rows| bounds(rows.iter()))
        {
            envelope(&mut model, &bbox);
        }
        if let Some(v) = manifest["volume_mm3"].as_f64() {
            model["volume_mm3"] = json!(v);
        }
        Self { model, details }
    }
}

impl Picks {
    pub(crate) fn part_names(&self) -> &[String] {
        &self.parts
    }

    pub(crate) fn inspect_model(&self, revision: i64) -> Value {
        let mut result = self.inventory.model.clone();
        result["tool"] = json!("inspect_model");
        result["ok"] = json!(true);
        result["revision"] = json!(revision);
        result["units"] = json!("mm");
        result
    }

    pub(crate) fn inspect_part(&self, revision: i64, number: usize) -> Option<Value> {
        let mut result = self.inventory.details.get(number.checked_sub(1)?)?.clone();
        result["tool"] = json!("inspect_part");
        result["ok"] = json!(true);
        result["revision"] = json!(revision);
        result["units"] = json!("mm");
        Some(result)
    }
}
