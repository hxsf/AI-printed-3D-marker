//! Convert a kernel-frozen selection into one numbered, bounded observation.
//! All CAD locators stay on the host. The model gets short local names only.
use super::{Pick, Result, bounds, unresolved_pick};
use crate::snapshot::hash;
use serde_json::{Value, json};
use std::collections::BTreeSet;

fn member<'a>(index: &'a Value, reference: &Value, part: &str, kind: &str) -> Result<&'a Value> {
    let id = reference["element_id"]
        .as_str()
        .ok_or_else(unresolved_pick)?;
    let ordinal = id
        .strip_prefix(kind)
        .and_then(|s| s.strip_prefix('-'))
        .and_then(|s| s.parse::<usize>().ok())
        .filter(|n| *n > 0)
        .ok_or_else(unresolved_pick)?;
    let rows = if kind == "edge" { "edges" } else { "faces" };
    let row = index[rows].get(ordinal - 1).ok_or_else(unresolved_pick)?;
    // The archive has already checked the complete identity of every index
    // row, including its CAD preview (distinct from the API preview UUID).
    if reference["kind"] != kind
        || reference["part_id"] != part
        || row["element_id"] != id
        || row["ordinal"] != ordinal
        || row["reference"] != *reference
    {
        return Err(unresolved_pick());
    }
    Ok(row)
}

// cad_samples/review/loops.py hashes json.dumps([identity, sorted_ordinals],
// sort_keys=True). CAD identity is a flat string map. Match Python's ASCII
// escaping as well as its separators, even for a non-ASCII model UID.
fn loop_id(identity: &Value, ordinals: BTreeSet<u64>) -> Result<String> {
    let mut pairs = identity
        .as_object()
        .ok_or_else(unresolved_pick)?
        .iter()
        .map(|(key, value)| format!("\"{key}\": {value}"))
        .collect::<Vec<_>>();
    pairs.sort();
    let members = ordinals.into_iter().collect::<Vec<_>>();
    let encoded = format!("[{{{}}}, {members:?}]", pairs.join(", "));
    let mut ascii = String::new();
    for unit in encoded.encode_utf16() {
        if unit < 127 {
            ascii.push(unit as u8 as char);
        } else {
            ascii.push_str(&format!("\\u{unit:04x}"));
        }
    }
    Ok(format!("loop-{}", hash(ascii.as_bytes())))
}

pub(super) fn edge_loop(n: usize, ring: &Value, index: &Value, parts: &[String]) -> Result<Pick> {
    let refs = ring["edge_references"]
        .as_array()
        .ok_or_else(unresolved_pick)?;
    let part = refs
        .first()
        .and_then(|r| r["part_id"].as_str())
        .filter(|id| parts.iter().any(|p| p == id))
        .ok_or_else(unresolved_pick)?;
    let faces = ring["face_boundaries"]
        .as_array()
        .filter(|f| !f.is_empty())
        .ok_or_else(unresolved_pick)?;
    if ring["closed"] != true {
        return Err(unresolved_pick());
    }
    let mut ordinals = BTreeSet::new();
    let mut rows = Vec::with_capacity(refs.len());
    let mut perimeter = 0.;
    for reference in refs {
        let row = member(index, reference, part, "edge")?;
        if !ordinals.insert(row["ordinal"].as_u64().ok_or_else(unresolved_pick)?) {
            return Err(unresolved_pick());
        }
        perimeter += row["description"]["length_mm"]
            .as_f64()
            .filter(|l| *l > 0.)
            .ok_or_else(unresolved_pick)?;
        rows.push(row);
    }
    if ring["loop_id"] != loop_id(&index["identity"], ordinals)? || !perimeter.is_finite() {
        return Err(unresolved_pick());
    }
    // Resolve every boundary, even when only a prefix fits in the observation.
    let mut boundaries = Vec::new();
    for boundary in faces {
        let face = member(index, &boundary["face_reference"], part, "face")?;
        let role = boundary["role"]
            .as_str()
            .filter(|s| matches!(*s, "inner" | "outer" | "periodic_trim"))
            .ok_or_else(unresolved_pick)?;
        if boundaries.len() < 6 {
            boundaries.push(json!({"face":face["element_id"],"role":role}));
        }
    }
    let summary = json!({"pick":n, "part":part, "kind":"edge_loop", "edge_count":refs.len()});
    let mut detail = summary.clone();
    detail["closed"] = json!(true);
    detail["perimeter_mm"] = json!(perimeter);
    detail["edges"] = json!(
        rows.iter()
            .take(12)
            .map(|row| &row["element_id"])
            .collect::<Vec<_>>()
    );
    detail["boundaries"] = json!(boundaries);
    if refs.len() > 12 || faces.len() > 6 {
        detail["truncated"] = json!(true);
    }
    if let Some(box_mm) = bounds(rows.iter().copied()) {
        detail["bbox_mm"] = box_mm;
    }
    // Only a single, closed analytic circle determines a ring diameter.
    if let [row] = rows.as_slice()
        && row["description"]["geometry_type"] == "CIRCLE"
        && row["analytic"]["closed"] == true
        && let Some(diameter) = row["analytic"]["diameter_mm"].as_f64().filter(|d| *d > 0.)
    {
        detail["diameter_mm"] = json!(diameter);
        for k in ["circle_center_mm", "axis_xyz"] {
            if let Ok(v) = serde_json::from_value::<[f64; 3]>(row["analytic"][k].clone()) {
                detail[k] = json!(v);
            }
        }
    }
    Ok(Pick {
        reference: None,
        part: Some(part.to_owned()),
        summary,
        detail,
    })
}

#[cfg(test)]
mod tests {
    use super::super::Picks;
    use serde_json::json;

    #[test]
    fn one_ring_one_number_and_no_arbitrary_distance_edge() {
        let identity = json!({"version":"v1","model_uid":"doc","part_id":"model",
            "preview_id":"cad","geometry_sha256":"a".repeat(64)});
        let row = |kind: &str, i: usize| {
            let id = format!("{kind}-{i:04}");
            let mut reference = identity.clone();
            reference["kind"] = json!(kind);
            reference["part_id"] = json!("left");
            reference["element_id"] = json!(id);
            json!({"element_id":id, "ordinal":i, "reference":reference,
                "description":{"length_mm":12.5}})
        };
        let index = json!({"identity":identity,"faces":[row("face",1)],
            "edges":[row("edge",1),row("edge",2)]});
        // Fingerprint from the Python ring protocol, sorted by kernel ordinal.
        let mut tags = json!([{"preview_id":"api","source":{"kind":"edge_loop","ring":{
            "closed":true,"loop_id":"loop-db93212d5eda319276b0cf47b76dcc2595d6ea91af09f9259a77cc6f7e1df7bb",
            "face_boundaries":[{"role":"inner","face_reference":index["faces"][0]["reference"]}],
            "edge_references":[index["edges"][1]["reference"],index["edges"][0]["reference"]]
        }}},{"preview_id":"api","source":{"kind":"annotation","annotation":{
            "reference":{"preview_id":"api","kind":"part","entity_id":"right"}
        }}}]);
        let resolve = |items: &serde_json::Value| {
            Picks::from_geometry(
                "api",
                &index,
                &json!({}),
                items.as_array().unwrap().iter(),
                vec!["left".into(), "right".into()],
            )
        };
        let picks = resolve(&tags).unwrap();
        let ring = picks.get(1).unwrap();
        assert_eq!(ring.detail["perimeter_mm"], 25.);
        assert!(ring.reference.is_none());
        assert_eq!(picks.target(Some(1)).unwrap().unwrap().part_id, "left");
        assert_eq!(picks.target(Some(2)).unwrap().unwrap().part_id, "right");
        tags[0]["source"]["ring"]["edge_references"][1]["part_id"] = json!("right");
        assert!(resolve(&tags).is_err());
    }
}
