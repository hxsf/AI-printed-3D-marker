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

fn xyz(value: &Value) -> Result<[f64; 3]> {
    serde_json::from_value(value.clone()).map_err(|_| unresolved_pick())
}

// freeze verified the section BREP bytes. Its edge ordinals are local to
// this cut, never ordinals in the model. Display axes may rotate in-plane.
fn check_cut(capture: &Value, section: &Value, index: &Value) -> Result<()> {
    if section["schema"] != "cad-plane-section/v1"
        || section["identity"] != index["identity"]
        || section.get("comparison").is_some()
        || section["section_id"] != capture["section_id"]
        || section["revision"] != capture["revision"]
        || section["plane"]["units"] != "mm"
        || section["brep"]["sha256"] != capture["brep_sha256"]
        || !capture["brep_sha256"]
            .as_str()
            .is_some_and(|d| d.len() == 64 && d.bytes().all(|b| b.is_ascii_hexdigit()))
    {
        return Err(unresolved_pick());
    }
    for key in ["origin", "normal"] {
        let saved = xyz(&capture["plane"][key])?;
        let exact = xyz(&section["plane"][key])?;
        if saved.iter().zip(exact).any(|(a, b)| (a - b).abs() > 1e-7) {
            return Err(unresolved_pick());
        }
    }
    Ok(())
}

pub(super) fn contour(n: usize, source: &Value, index: &Value, parts: &[String]) -> Result<Pick> {
    let section = &source["section"];
    check_cut(source, section, index)?;
    let ordinal = source["edge_ordinal"]
        .as_u64()
        .and_then(|i| usize::try_from(i).ok())
        .filter(|i| *i > 0)
        .ok_or_else(unresolved_pick)?;
    let edge = &section["edges"][ordinal - 1];
    if edge["brep_edge_ordinal"] != ordinal {
        return Err(unresolved_pick());
    }
    let closed = edge["closed"].as_bool().ok_or_else(unresolved_pick)?;
    let geometry = edge["geometry_type"]
        .as_str()
        .filter(|s| s.len() <= 32 && s.bytes().all(|b| b.is_ascii_uppercase() || b == b'_'))
        .ok_or_else(unresolved_pick)?;
    let length = edge["length_mm"]
        .as_f64()
        .filter(|s| *s > 0.)
        .ok_or_else(unresolved_pick)?;
    let start = xyz(&edge["start_mm"])?;
    let end = xyz(&edge["end_mm"])?;
    let mut summary = json!({"pick":n, "kind":"section_contour","geometry":geometry,
        "section_edge":ordinal,"section_revision":section["revision"]});
    // A cut over an assembly does not identify the originating solid.
    let part = if let [only] = parts {
        summary["part"] = json!(only);
        Some(only.clone())
    } else {
        None
    };
    if let Some(endpoint) = source.get("endpoint") {
        let point = match (closed, endpoint.as_str()) {
            (false, Some("start")) => start,
            (false, Some("end")) => end,
            _ => return Err(unresolved_pick()),
        };
        summary["endpoint"] = endpoint.clone();
        summary["point_mm"] = json!(point);
    }
    let mut detail = summary.clone();
    detail["origin_mm"] = section["plane"]["origin"].clone();
    detail["normal_xyz"] = section["plane"]["normal"].clone();
    detail["length_mm"] = json!(length);
    detail["closed"] = json!(closed);
    detail["start_mm"] = json!(start);
    detail["end_mm"] = json!(end);
    if matches!(geometry, "CIRCLE" | "ELLIPSE") {
        detail["center_mm"] = json!(xyz(&edge["centre_mm"])?);
        for key in ["radius_mm", "major_radius_mm", "minor_radius_mm"] {
            if let Some(value) = edge[key].as_f64().filter(|r| *r > 0.) {
                detail[key] = json!(value);
            }
        }
    }
    Ok(Pick {
        reference: None,
        part,
        summary,
        detail,
    })
}

// Only derived directions and a verified, rounded mesh hit are available
// through inspect_pick. Never copy the camera, raw click or annotation text.
pub(super) fn view_hint(source: &Value) -> Result<Option<Value>> {
    let frame = match source["kind"].as_str() {
        Some("view_ink") => &source["frame"],
        Some("section_contour") => source,
        _ => &source["view"],
    };
    if matches!(frame["kind"].as_str(), Some("section" | "section_contour")) {
        let plane = &frame["plane"];
        // Older contours may carry just the verified plane and no display axes.
        if plane.get("horizontal_axis").is_none() || plane.get("vertical_axis").is_none() {
            return Ok(None);
        }
        let sign = if frame["view"]["flipped"] == true {
            -1.
        } else {
            1.
        };
        return Ok(Some(json!({
            "view_direction_xyz":xyz(&plane["normal"])?.map(|v| -sign * v),
            "screen_right_xyz":xyz(&plane["horizontal_axis"])?.map(|v| sign * v),
            "screen_up_xyz":xyz(&plane["vertical_axis"])?
        })));
    }
    let mut hint = json!({});
    if source["kind"] == "annotation"
        && source["annotation"]["reference"]["kind"] == "face"
        && let Some(hit) = source.get("display_hit")
    {
        hint["approx_mesh_hit"] = json!({
            "point_mm":xyz(&hit["point_mm"])?.map(|v| (v * 100.).round() / 100.),
            "triangle_normal_xyz":xyz(&hit["normal_xyz"])?.map(|v| (v * 10000.).round() / 10000.),
            "hint_only":true
        });
    }
    let pose = &frame["pose"];
    if pose.is_null() {
        return Ok(hint.get("approx_mesh_hit").is_some().then_some(hint));
    }
    // Orthographic OrbitControls uses world +Y up, which is CAD +Z.
    let [x, y, z] = xyz(&pose["position"])?;
    let [a, b, c] = xyz(&pose["target"])?;
    let dir = [a - x, z - c, b - y];
    let length = dir[0].hypot(dir[1]).hypot(dir[2]);
    if !length.is_finite() || length == 0. {
        return Ok(hint.get("approx_mesh_hit").is_some().then_some(hint));
    }
    let [dx, dy, dz] = dir.map(|v| v / length);
    hint["view_direction_xyz"] = json!([dx, dy, dz]);
    let horizontal = dx.hypot(dy);
    if horizontal > 1e-10 {
        hint["screen_right_xyz"] = json!([dy / horizontal, -dx / horizontal, 0.]);
        hint["screen_up_xyz"] = json!([-dx * dz / horizontal, -dy * dz / horizontal, horizontal]);
    }
    Ok(Some(hint))
}

// Resolve the two arrow ends independently. Snapping identifies an element,
// never a precise point on it or an implicit edit/measurement selection.
fn anchor_fact(anchor: &Value, source: &Value, preview: &str, index: &Value) -> Result<Value> {
    let frame = &source["frame"];
    match (frame["kind"].as_str(), anchor["kind"].as_str()) {
        (Some("model"), Some("model")) => {
            let reference = &anchor["cad_reference"];
            let api = &anchor["reference"];
            let part = reference["part_id"].as_str().ok_or_else(unresolved_pick)?;
            let kind = reference["kind"]
                .as_str()
                .filter(|s| matches!(*s, "face" | "edge"))
                .ok_or_else(unresolved_pick)?;
            let row = member(index, reference, part, kind)?;
            let id = row["element_id"].as_str().ok_or_else(unresolved_pick)?;
            if api["preview_id"] != preview
                || api["kind"] != kind
                || api["entity_id"] != format!("{part}/{id}")
            {
                return Err(unresolved_pick());
            }
            let mut fact = json!({"part":part,"kind":kind,"element":id});
            let d = &row["description"];
            if let Some(t) = d["geometry_type"]
                .as_str()
                .filter(|s| s.len() <= 32 && s.bytes().all(|b| b.is_ascii_uppercase() || b == b'_'))
            {
                fact["geometry"] = json!(t);
            }
            if let Ok(center) = xyz(&d["centre_mm"]) {
                fact["element_center_mm"] = json!(center);
            }
            for key in ["normal_xyz", "tangent_xyz"] {
                if let Ok(direction) = xyz(&d[key]) {
                    fact[key] = json!(direction);
                }
            }
            Ok(fact)
        }
        (Some("section"), Some("section")) => {
            // check_cut has verified the section against this revision.
            let ordinal = anchor["edge_ordinal"]
                .as_u64()
                .and_then(|n| usize::try_from(n).ok())
                .filter(|n| *n > 0)
                .ok_or_else(unresolved_pick)?;
            let edge = &source["section"]["edges"][ordinal - 1];
            if edge["brep_edge_ordinal"] != ordinal {
                return Err(unresolved_pick());
            }
            let mut fact = json!({"kind":"section_contour","section_edge":ordinal,
                "section_revision":source["section"]["revision"]});
            if let Some(endpoint) = anchor.get("endpoint") {
                let key = match (edge["closed"].as_bool(), endpoint.as_str()) {
                    (Some(false), Some("start")) => "start_mm",
                    (Some(false), Some("end")) => "end_mm",
                    _ => return Err(unresolved_pick()),
                };
                fact["endpoint"] = endpoint.clone();
                fact["point_mm"] = json!(xyz(&edge[key])?);
            }
            Ok(fact)
        }
        _ => Err(unresolved_pick()),
    }
}

// Keep the most visible bends, not the samples taken while the pen slowed
// down. Bound the result even for a long, noisy stroke. Work in screen axes.
fn screen_path(points: &[[f64; 2]], aspect: f64) -> Vec<[u8; 2]> {
    let mut keep = vec![0, points.len() - 1];
    while keep.len() < 8 {
        let mut best = None;
        let mut error = 0.005 * aspect.min(1.);
        for (span, pair) in keep.windows(2).enumerate() {
            let [x, y] = points[pair[0]];
            let relative = |[u, v]: [f64; 2]| ((u - x) * aspect, v - y);
            let (dx, dy) = relative(points[pair[1]]);
            let length2 = (dx * dx + dy * dy).max(f64::EPSILON);
            for (i, &point) in points.iter().enumerate().take(pair[1]).skip(pair[0] + 1) {
                let (px, py) = relative(point);
                let t = ((px * dx + py * dy) / length2).clamp(0., 1.);
                let deviation = (px - t * dx).hypot(py - t * dy);
                if deviation > error {
                    error = deviation;
                    best = Some((span + 1, i));
                }
            }
        }
        let Some((slot, i)) = best else { break };
        keep.insert(slot, i);
    }
    let mut path: Vec<_> = keep
        .into_iter()
        .map(|i| points[i].map(|v| (v * 100.).round() as u8))
        .collect();
    path.dedup();
    path
}

// Viewport hints and verified anchor facts stay separate. Neither promotes
// ink to a picked entity, even when one endpoint was snapped.
pub(super) fn ink(
    n: usize,
    source: &Value,
    preview: &str,
    index: &Value,
    manifest: &Value,
) -> Result<Pick> {
    let frame = &source["frame"];
    let points: Vec<[f64; 2]> =
        serde_json::from_value(source["points"].clone()).map_err(|_| unresolved_pick())?;
    let drawing = source["drawing"].as_str().ok_or_else(unresolved_pick)?;
    let mut low = [1.0_f64; 2];
    let mut high = [0.0_f64; 2];
    for point in &points {
        for axis in 0..2 {
            if !(0.0..=1.0).contains(&point[axis]) {
                return Err(unresolved_pick());
            }
            low[axis] = low[axis].min(point[axis]);
            high[axis] = high[axis].max(point[axis]);
        }
    }
    match frame["kind"].as_str() {
        Some("model")
            if frame["glb_sha256"].is_string()
                && frame["glb_sha256"] == manifest["artifacts"]["model.glb"]["sha256"] => {}
        Some("section") => check_cut(frame, &source["section"], index)?,
        _ => return Err(unresolved_pick()),
    }
    let mut summary = json!({"pick":n,"kind":"view_ink","drawing":drawing,
        "view":frame["kind"],"hint_only":true});
    let mut detail = summary.clone();
    let percent = |xy: &[f64; 2]| xy.map(|v| (v * 100.).round() as u8);
    let mut screen = json!({"space":"screen % from top left, x right y down"});
    match (drawing, points.as_slice()) {
        ("arrow", [tail, tip]) => {
            screen["from"] = json!(percent(tail));
            screen["to"] = json!(percent(tip));
        }
        ("text", [point]) => screen["at"] = json!(percent(point)),
        ("brush" | "lasso", [_, _, ..]) => {
            screen["box"] = json!([percent(&low), percent(&high)]);
            if let Some(aspect) = source["aspect"]
                .as_f64()
                .filter(|a| (0.05..=20.).contains(a))
            {
                let path = screen_path(&points, aspect);
                if path.len() > 1 {
                    screen["approx_path"] = json!(path);
                    screen["closed"] = json!(drawing == "lasso");
                    screen["width_over_height"] = json!((aspect * 100.).round() / 100.);
                }
            }
        }
        _ => return Err(unresolved_pick()),
    }
    detail["screen_hint"] = screen;
    if let Some(anchors) = source.get("anchors") {
        let slots: &[&str] = match drawing {
            "arrow" => &["from", "to"],
            "text" => &["at"],
            _ => return Err(unresolved_pick()),
        };
        let anchors = anchors
            .as_array()
            .filter(|a| a.len() == slots.len())
            .ok_or_else(unresolved_pick)?;
        for (&slot, anchor) in slots.iter().zip(anchors) {
            if !anchor.is_null() {
                detail["anchors"][slot] = anchor_fact(anchor, source, preview, index)?;
                summary["anchored"] = json!(true);
            }
        }
    }
    Ok(Pick {
        reference: None,
        part: None,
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
        assert_eq!(picks.target(Some(1)).unwrap().unwrap().edit.parts, ["left"]);
        assert_eq!(
            picks.target(Some(2)).unwrap().unwrap().edit.parts,
            ["right"]
        );
        let request = picks
            .proposed_scope(vec![2, 1], vec!["Clip".into()])
            .unwrap();
        assert_eq!(request.parts, ["right", "left"]);
        let scope = picks.approve(request).unwrap();
        assert_eq!(
            scope.output().map(String::as_str).collect::<Vec<_>>(),
            ["left", "right", "Clip"]
        );
        assert!(picks.proposed_scope(vec![1, 1], vec![]).is_err());
        assert!(picks.proposed_scope(vec![1], vec!["right".into()]).is_err());
        assert!(picks.proposed_scope(vec![3], vec![]).is_err());
        tags[0]["source"]["ring"]["edge_references"][1]["part_id"] = json!("right");
        assert!(resolve(&tags).is_err());
    }
    #[test]
    fn section_endpoint_and_ink_cannot_choose_an_assembly_part() {
        let identity = json!({"preview_id":"cad"});
        let plane = json!({"units":"mm","origin":[0,0,1],"normal":[0,0,1]});
        let section = json!({"schema":"cad-plane-section/v1","identity":identity,
            "section_id":"cut","revision":2,"plane":plane,"brep":{"sha256":"a".repeat(64)},
            "edges":[{"brep_edge_ordinal":1,"closed":false,"geometry_type":"LINE",
                "start_mm":[1,0,1],"end_mm":[4,0,1],"length_mm":3}]});
        let mut marks = json!([{"preview_id":"api","source":{"kind":"section_contour",
            "endpoint":"end","edge_ordinal":1,"section_id":"cut","revision":2,
            "brep_sha256":"a".repeat(64),"plane":plane,"section":section}},
            {"preview_id":"api","source":{"kind":"view_ink","drawing":"text",
              "text":"private","points":[[0.2,0.3]],"frame":{"kind":"model",
              "glb_sha256":"b".repeat(64),"pose":{"position":[1,1,1],"target":[0,0,0]}}}}]);
        let resolve = |items: &serde_json::Value| {
            Picks::from_geometry(
                "api",
                &json!({"identity":identity}),
                &json!({"artifacts":{"model.glb":{"sha256":"b".repeat(64)}}}),
                items.as_array().unwrap().iter(),
                vec!["left".into(), "right".into()],
            )
        };
        let picks = resolve(&marks).unwrap();
        assert_eq!(
            picks.get(1).unwrap().detail["point_mm"],
            json!([4., 0., 1.])
        );
        assert!(!picks.get(2).unwrap().detail.to_string().contains("private"));
        assert!(picks.owners.is_empty() && picks.target(None).is_err());
        let single = Picks::from_geometry(
            "api",
            &json!({"identity":identity}),
            &json!({"artifacts":{"model.glb":{"sha256":"b".repeat(64)}}}),
            marks.as_array().unwrap().iter().skip(1),
            vec!["model".into()],
        )
        .unwrap();
        assert!(single.target(None).unwrap().is_none());
        assert!(single.target(Some(1)).is_err());
        marks[0]["source"]["brep_sha256"] = json!("c".repeat(64));
        assert!(resolve(&marks).is_err());
    }
}
