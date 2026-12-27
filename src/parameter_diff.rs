//! Binding checks for authorized modified and added parts from the trusted CAD runner.
//! The snapshot validator establishes file integrity; this does not prove CAD geometry.
use crate::snapshot::{Artifact, ValidatedSnapshot};
use crate::source_edit::EditScope;
use crate::store::{Error, Result};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};

fn mismatch(message: impl Into<String>) -> Error {
    Error::new(422, "parameter_diff_mismatch", message)
}

#[cfg(test)]
fn validate_result(snapshot: &ValidatedSnapshot, before: &Value) -> Result<()> {
    validate_target(snapshot, before, None).map(drop)
}

// The API resolves the authorized order independently of the runner report.
pub(crate) fn validate_target(
    snapshot: &ValidatedSnapshot,
    before: &Value,
    scope: Option<&EditScope>,
) -> Result<Value> {
    validate_diff(
        &snapshot.manifest,
        &snapshot.identity,
        &snapshot.artifacts,
        before,
        scope,
        false,
    )
}

// Read-only compatibility for bound single-root archives. The caller revalidates
// manifest/file hashes and root identities before allowing the old missing-part GLB form.
pub(crate) fn validate_legacy_archive(
    manifest: &Value,
    after: &Value,
    artifacts: &[Artifact],
    before: &Value,
) -> Result<Value> {
    validate_diff(manifest, after, artifacts, before, None, true)
}

// For an addition the entire child solid must be accounted for by an
// added-only region. For an edit we require a before/after material delta.
// The parent inventory itself is verified separately against the frozen base.
fn scoped_changes<'a>(
    manifest: &Value,
    scope: &'a EditScope,
) -> Result<Vec<(&'a str, Option<f64>)>> {
    let invalid = || mismatch("Native part inventory does not match the authorized changes");
    let parts = manifest["native"]["parts"]
        .as_array()
        .filter(|parts| (2..=8).contains(&parts.len()))
        .ok_or_else(invalid)?;
    let old_count = parts
        .len()
        .checked_sub(scope.add.len())
        .ok_or_else(invalid)?;
    if old_count == 0
        || (old_count == 1 && !scope.parts.is_empty())
        || (scope.parts.is_empty() && scope.add.is_empty())
    {
        return Err(invalid());
    }
    let (existing, additions) = parts.split_at(old_count);
    let mut expected = Vec::new();
    let mut seen = BTreeSet::new();
    for id in &scope.parts {
        if !seen.insert(id) || !existing.iter().any(|p| p["tip"] == id.as_str()) {
            return Err(invalid());
        }
        expected.push((id.as_str(), None));
    }
    for (id, part) in scope.add.iter().zip(additions) {
        if !seen.insert(id)
            || part["tip"] != id.as_str()
            || existing.iter().any(|p| p["tip"] == id.as_str())
        {
            return Err(invalid());
        }
        let volume = part["volume_mm3"]
            .as_f64()
            .filter(|v| v.is_finite() && *v > 0.0)
            .ok_or_else(invalid)?;
        expected.push((id.as_str(), Some(volume)));
    }
    Ok(expected)
}

fn validate_diff(
    manifest: &Value,
    after: &Value,
    artifacts: &[Artifact],
    before: &Value,
    scope: Option<&EditScope>,
    allow_legacy_missing_part: bool,
) -> Result<Value> {
    for field in ["preview_id", "model_uid", "part_id"] {
        if before[field].as_str().is_none_or(str::is_empty) {
            return Err(mismatch(
                "Parameter difference requires a complete base identity",
            ));
        }
    }
    if manifest["base_preview_id"] != before["preview_id"]
        || after["preview_id"].as_str().is_none_or(str::is_empty)
        || after["preview_id"] == before["preview_id"]
        || after["model_uid"] != before["model_uid"]
        || after["part_id"] != before["part_id"]
    {
        return Err(mismatch(
            "Parameter difference base or candidate identity mismatch",
        ));
    }
    let mut files: BTreeMap<&str, &Artifact> = BTreeMap::new();
    for artifact in artifacts {
        if artifact.name.starts_with("comparison/") {
            return Err(mismatch(
                "Parameter differences cannot include a part-comparison report",
            ));
        }
        if artifact.name.starts_with("diff/") && files.insert(&artifact.name, artifact).is_some() {
            return Err(mismatch("Duplicate parameter difference artifact"));
        }
    }
    let report = files
        .get("diff/diff.json")
        .ok_or_else(|| mismatch("Missing parameter difference report"))?;
    let report: Value = serde_json::from_slice(&report.bytes)
        .map_err(|_| mismatch("Malformed parameter difference report"))?;
    if report["schema"] != "cad-geometric-diff/v1"
        || report["units"] != "mm"
        || report["before"] != *before
        || report["after"] != *after
        || report["volume_tolerance_mm3"].as_f64() != Some(1e-7)
    {
        return Err(mismatch(
            "Parameter difference report identity or units mismatch",
        ));
    }
    let changes = report["changes"]
        .as_array()
        .ok_or_else(|| mismatch("Missing parameter difference changes"))?;
    let authorized = if let Some(scope) = scope {
        if before["version"] != crate::source_project::NATIVE_VERSION
            || after["version"] != before["version"]
        {
            return Err(mismatch("Only native FreeCAD supports named part edits"));
        }
        scoped_changes(manifest, scope)?
    } else if changes.is_empty() {
        vec![]
    } else {
        vec![(before["part_id"].as_str().unwrap(), None)]
    };
    if authorized.len() != changes.len() {
        return Err(mismatch(
            "Each authorized part must have one geometric change",
        ));
    }
    let inventory = report["artifacts"]
        .as_object()
        .ok_or_else(|| mismatch("Missing parameter difference artifact inventory"))?;
    let mut described = BTreeSet::new();
    let mut expected = BTreeSet::from(["diff/diff.json".to_owned()]);
    for (i, (change, (part_id, addition))) in changes.iter().zip(authorized).enumerate() {
        let change_id = format!("solid-difference-{}", i + 1);
        let prefix = if changes.len() > 1 {
            format!("{change_id}/")
        } else {
            String::new()
        };
        let kind = if addition.is_some() {
            "added"
        } else {
            "modified"
        };
        if change["change_id"] != change_id
            || change["type"] != kind
            || change["part_id"] != part_id
            || change["location_status"] != "confirmed-by-kernel"
        {
            return Err(mismatch("Parameter difference change binding mismatch"));
        }
        let regions = change["regions"]
            .as_object()
            .ok_or_else(|| mismatch("Missing parameter difference regions"))?;
        if regions.keys().map(String::as_str).collect::<BTreeSet<_>>()
            != BTreeSet::from(["added", "removed"])
            || regions.values().all(Value::is_null)
        {
            return Err(mismatch(
                "A changed part requires added or removed material",
            ));
        }
        if let Some(volume) = addition
            && (!regions["removed"].is_null()
                || regions["added"]["solid_count"].as_u64() != Some(1)
                || regions["added"]["volume_mm3"]
                    .as_f64()
                    .is_none_or(|actual| (actual - volume).abs() > 1e-4))
        {
            return Err(mismatch("An addition must cover its entire single solid"));
        }
        for side in ["removed", "added"] {
            let region = &regions[side];
            if region.is_null() {
                continue;
            }
            if !region["volume_mm3"]
                .as_f64()
                .is_some_and(|volume| volume.is_finite() && volume > 0.0)
                || region["solid_count"]
                    .as_u64()
                    .is_none_or(|count| count == 0)
                || !valid_bounds(&region["bbox_mm"])
            {
                return Err(mismatch("Invalid parameter difference region measurements"));
            }
            for format in ["brep", "glb", "stl"] {
                let path = format!("{prefix}{side}/model.{format}");
                if region[format].as_str() != Some(path.as_str()) {
                    return Err(mismatch("Parameter difference region path mismatch"));
                }
                let name = format!("diff/{path}");
                let file = files
                    .get(name.as_str())
                    .ok_or_else(|| mismatch("Missing parameter difference region artifact"))?;
                if file.bytes.is_empty() {
                    return Err(mismatch("Parameter difference region artifact is empty"));
                }
                let descriptor = inventory
                    .get(&path)
                    .ok_or_else(|| mismatch("Missing parameter difference artifact descriptor"))?;
                if descriptor["sha256"].as_str() != Some(file.sha256.as_str())
                    || descriptor["bytes"].as_u64() != Some(file.bytes.len() as u64)
                {
                    return Err(mismatch(
                        "Parameter difference artifact digest or length mismatch",
                    ));
                }
                if format == "glb" {
                    validate_region_glb(
                        &file.bytes,
                        side,
                        before,
                        after,
                        part_id,
                        (changes.len() > 1).then_some(change_id.as_str()),
                        allow_legacy_missing_part,
                    )?;
                }
                described.insert(path);
                expected.insert(name);
            }
        }
    }
    if inventory.keys().cloned().collect::<BTreeSet<_>>() != described
        || files
            .keys()
            .map(|name| (*name).to_owned())
            .collect::<BTreeSet<_>>()
            != expected
    {
        return Err(mismatch("Parameter difference artifact set mismatch"));
    }
    Ok(report)
}

fn valid_bounds(value: &Value) -> bool {
    let Some(min) = value["min"]
        .as_array()
        .filter(|coordinates| coordinates.len() == 3)
    else {
        return false;
    };
    let Some(max) = value["max"]
        .as_array()
        .filter(|coordinates| coordinates.len() == 3)
    else {
        return false;
    };
    min.iter().zip(max).all(|(min, max)| {
        matches!((min.as_f64(), max.as_f64()), (Some(min), Some(max))
            if min.is_finite() && max.is_finite() && min <= max)
    })
}

fn read_u32(bytes: &[u8], offset: usize) -> Result<usize> {
    let end = offset
        .checked_add(4)
        .ok_or_else(|| mismatch("GLB size overflow"))?;
    let word = bytes
        .get(offset..end)
        .ok_or_else(|| mismatch("Truncated region GLB"))?;
    Ok(u32::from_le_bytes(word.try_into().unwrap()) as usize)
}

// Only the embedded binding and container bounds are checked, not meshes or CAD semantics.
fn validate_region_glb(
    bytes: &[u8],
    side: &str,
    before: &Value,
    after: &Value,
    part_id: &str,
    change_id: Option<&str>,
    allow_legacy_missing_part: bool,
) -> Result<()> {
    if bytes.get(..4) != Some(b"glTF")
        || read_u32(bytes, 4)? != 2
        || read_u32(bytes, 8)? != bytes.len()
    {
        return Err(mismatch("Invalid parameter difference GLB header"));
    }
    let mut chunks = Vec::new();
    let mut offset = 12usize;
    for kind in [b"JSON", b"BIN\0"] {
        let size = read_u32(bytes, offset)?;
        let start = offset
            .checked_add(8)
            .ok_or_else(|| mismatch("GLB size overflow"))?;
        let end = start
            .checked_add(size)
            .ok_or_else(|| mismatch("GLB size overflow"))?;
        if size % 4 != 0 || bytes.get(offset + 4..start) != Some(kind.as_slice()) {
            return Err(mismatch("Region GLB requires aligned JSON and BIN chunks"));
        }
        chunks.push(
            bytes
                .get(start..end)
                .ok_or_else(|| mismatch("Truncated region GLB chunk"))?,
        );
        offset = end;
    }
    if offset != bytes.len() {
        return Err(mismatch("Unexpected parameter difference GLB chunks"));
    }
    let document: Value = serde_json::from_slice(chunks[0])
        .map_err(|_| mismatch("Malformed parameter difference GLB JSON"))?;
    if document["asset"]["version"] != "2.0" || has_unsupported_glb_feature(&document) {
        return Err(mismatch("Unsupported parameter difference GLB feature"));
    }
    let extras = &document["asset"]["extras"];
    let identity = &extras["identity"];
    if identity["kind"] != "difference-region"
        || identity["region_id"] != side
        || change_id.is_some_and(|id| identity["change_id"] != id)
        || (change_id.is_none()
            && identity
                .get("change_id")
                .is_some_and(|id| id != "solid-difference-1"))
        || !(identity["part_id"] == part_id
            || (allow_legacy_missing_part
                && identity.get("part_id").is_none()
                && before["part_id"]
                    .as_str()
                    .is_some_and(|part| !part.is_empty())
                && before["part_id"] == after["part_id"]))
        || identity["before_preview_id"] != before["preview_id"]
        || identity["after_preview_id"] != after["preview_id"]
        || extras["cad_units"] != "mm"
        || extras["gltf_units"] != "m"
        || extras["cad_up_axis"] != "Z"
        || extras["gltf_up_axis"] != "Y"
        || extras["cad_to_gltf"] != "(x, y, z) -> (x, z, -y) / 1000"
    {
        return Err(mismatch(
            "Parameter difference GLB identity or coordinate system mismatch",
        ));
    }
    let buffers = document["buffers"]
        .as_array()
        .filter(|buffers| buffers.len() == 1)
        .ok_or_else(|| mismatch("Region GLB requires one embedded buffer"))?;
    let size = buffers[0]["byteLength"]
        .as_u64()
        .and_then(|size| usize::try_from(size).ok())
        .ok_or_else(|| mismatch("Invalid region GLB buffer length"))?;
    if size > chunks[1].len() || chunks[1].len() - size > 3 {
        return Err(mismatch("Region GLB embedded buffer length mismatch"));
    }
    Ok(())
}

fn has_unsupported_glb_feature(value: &Value) -> bool {
    match value {
        Value::Object(fields) => fields.iter().any(|(key, value)| {
            [
                "uri",
                "images",
                "extensions",
                "extensionsUsed",
                "extensionsRequired",
            ]
            .contains(&key.as_str())
                || has_unsupported_glb_feature(value)
        }),
        Value::Array(values) => values.iter().any(has_unsupported_glb_feature),
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::snapshot::hash;
    use serde_json::json;

    fn glb_document(side: &str, before: &Value, after: &Value) -> Value {
        json!({"asset":{"version":"2.0","extras":{
            "identity":{"kind":"difference-region","region_id":side,
                "part_id":before["part_id"],"before_preview_id":before["preview_id"],
                "after_preview_id":after["preview_id"]},
            "cad_units":"mm","gltf_units":"m","cad_up_axis":"Z","gltf_up_axis":"Y",
            "cad_to_gltf":"(x, y, z) -> (x, z, -y) / 1000"}},
            "buffers":[{"byteLength":4}]})
    }

    fn glb(document: &Value) -> Vec<u8> {
        let mut json = serde_json::to_vec(document).unwrap();
        while !json.len().is_multiple_of(4) {
            json.push(b' ');
        }
        let mut bytes = b"glTF".to_vec();
        bytes.extend_from_slice(&2u32.to_le_bytes());
        bytes.extend_from_slice(&((12 + 8 + json.len() + 8 + 4) as u32).to_le_bytes());
        bytes.extend_from_slice(&(json.len() as u32).to_le_bytes());
        bytes.extend_from_slice(b"JSON");
        bytes.extend_from_slice(&json);
        bytes.extend_from_slice(&4u32.to_le_bytes());
        bytes.extend_from_slice(b"BIN\0");
        bytes.extend_from_slice(&[0; 4]);
        bytes
    }

    fn artifact(name: &str, bytes: Vec<u8>) -> Artifact {
        Artifact {
            name: name.to_owned(),
            sha256: hash(&bytes),
            bytes,
            media_type: "application/octet-stream",
        }
    }

    fn fixture(sides: &[&str]) -> (ValidatedSnapshot, Value) {
        let before = json!({"preview_id":"root","model_uid":"project","part_id":"square-washer",
            "geometry_sha256":"before","version":"v1"});
        let after = json!({"preview_id":"child","model_uid":"project","part_id":"square-washer",
            "geometry_sha256":"after","version":"v1"});
        let mut regions = json!({"removed":null,"added":null});
        let mut inventory = serde_json::Map::new();
        let mut artifacts = vec![artifact("model.brep", b"not inspected here".to_vec())];
        for &side in sides {
            regions[side] = json!({"volume_mm3":3.2,"solid_count":1,
                "bbox_mm":{"min":[-2,-2,0],"max":[2,2,4]},
                "brep":format!("{side}/model.brep"),"glb":format!("{side}/model.glb"),
                "stl":format!("{side}/model.stl")});
            for format in ["brep", "glb", "stl"] {
                let bytes = if format == "glb" {
                    glb(&glb_document(side, &before, &after))
                } else {
                    format!("synthetic {side} {format}").into_bytes()
                };
                let path = format!("{side}/model.{format}");
                let file = artifact(&format!("diff/{path}"), bytes);
                inventory.insert(path, json!({"sha256":file.sha256,"bytes":file.bytes.len()}));
                artifacts.push(file);
            }
        }
        let changes = if sides.is_empty() {
            json!([])
        } else {
            json!([{"change_id":"solid-difference-1","type":"modified","part_id":"square-washer",
                "location_status":"confirmed-by-kernel","regions":regions}])
        };
        let report = json!({"schema":"cad-geometric-diff/v1","units":"mm","before":before,
            "after":after,"volume_tolerance_mm3":1e-7,"changes":changes,"artifacts":inventory});
        artifacts.push(artifact(
            "diff/diff.json",
            serde_json::to_vec(&report).unwrap(),
        ));
        (
            ValidatedSnapshot {
                manifest: json!({"base_preview_id":"root"}),
                identity: after,
                source_python: String::new(),
                parameters: json!({}),
                geometry_refs: vec![],
                artifacts,
            },
            before,
        )
    }

    fn change_report(snapshot: &mut ValidatedSnapshot, mutate: impl FnOnce(&mut Value)) {
        let report = snapshot
            .artifacts
            .iter_mut()
            .find(|file| file.name == "diff/diff.json")
            .unwrap();
        let mut value: Value = serde_json::from_slice(&report.bytes).unwrap();
        mutate(&mut value);
        *report = artifact("diff/diff.json", serde_json::to_vec(&value).unwrap());
    }

    fn replace_glb(snapshot: &mut ValidatedSnapshot, bytes: Vec<u8>) {
        let file = snapshot
            .artifacts
            .iter_mut()
            .find(|file| file.name == "diff/removed/model.glb")
            .unwrap();
        *file = artifact("diff/removed/model.glb", bytes);
        let descriptor = json!({"sha256":file.sha256,"bytes":file.bytes.len()});
        change_report(snapshot, |report| {
            report["artifacts"]["removed/model.glb"] = descriptor
        });
    }

    fn rejected(snapshot: &ValidatedSnapshot, before: &Value) {
        let error = validate_result(snapshot, before).unwrap_err();
        assert_eq!(error.status, 422);
        assert_eq!(error.code, "parameter_diff_mismatch");
    }

    #[test]
    fn legacy_missing_part_compatibility_does_not_relax_parameter_archive_validation() {
        let (mut snapshot, before) = fixture(&["removed"]);
        let mut document = glb_document("removed", &before, &snapshot.identity);
        document["asset"]["extras"]["identity"]
            .as_object_mut()
            .unwrap()
            .remove("part_id");
        replace_glb(&mut snapshot, glb(&document));
        validate_legacy_archive(
            &snapshot.manifest,
            &snapshot.identity,
            &snapshot.artifacts,
            &before,
        )
        .unwrap();
        rejected(&snapshot, &before);
        document["asset"]["extras"]["identity"]["part_id"] = Value::Null;
        replace_glb(&mut snapshot, glb(&document));
        assert!(
            validate_legacy_archive(
                &snapshot.manifest,
                &snapshot.identity,
                &snapshot.artifacts,
                &before
            )
            .is_err()
        );
    }

    #[test]
    fn accepts_empty_and_either_or_both_material_regions() {
        for sides in [
            &[][..],
            &["removed"][..],
            &["added"][..],
            &["removed", "added"][..],
        ] {
            let (snapshot, before) = fixture(sides);
            validate_result(&snapshot, &before).unwrap();
        }
    }

    #[test]
    fn rejects_wrong_pair_and_report_binding() {
        for (pointer, value) in [
            ("/schema", json!("wrong")),
            ("/units", json!("m")),
            ("/before/preview_id", json!("other")),
            ("/after/geometry_sha256", json!("other")),
            ("/volume_tolerance_mm3", json!(0.001)),
            ("/changes/0/change_id", json!("solid-difference-2")),
            ("/changes/0/type", json!("added")),
            ("/changes/0/part_id", json!("fan-seat")),
            ("/changes/0/location_status", json!("estimated")),
        ] {
            let (mut snapshot, before) = fixture(&["removed"]);
            change_report(&mut snapshot, |report| {
                *report.pointer_mut(pointer).unwrap() = value
            });
            rejected(&snapshot, &before);
        }
        for field in ["preview_id", "model_uid", "part_id"] {
            let (mut snapshot, before) = fixture(&["removed"]);
            snapshot.identity[field] = if field == "preview_id" {
                before[field].clone()
            } else {
                json!("other")
            };
            rejected(&snapshot, &before);
        }
        let (mut snapshot, before) = fixture(&["removed"]);
        snapshot.manifest["base_preview_id"] = json!("other");
        rejected(&snapshot, &before);
    }

    #[test]
    fn rejects_invalid_regions_and_change_count() {
        for (pointer, value) in [
            ("/changes/0/regions/removed/volume_mm3", json!(0)),
            ("/changes/0/regions/removed/volume_mm3", json!(null)),
            ("/changes/0/regions/removed/solid_count", json!(0)),
            ("/changes/0/regions/removed/solid_count", json!(1.5)),
            ("/changes/0/regions/removed/bbox_mm/min", json!([3, -2, 0])),
            ("/changes/0/regions/removed/bbox_mm/max", json!([2, 2])),
            (
                "/changes/0/regions/removed/bbox_mm/max",
                json!([2, "Infinity", 4]),
            ),
            ("/changes/0/regions/removed/brep", json!("../model.brep")),
            ("/changes/0/regions", json!({"added":null,"removed":null})),
            ("/changes/0/regions", json!({"removed":null})),
            (
                "/changes/0/regions",
                json!({"removed":null,"added":null,"other":null}),
            ),
        ] {
            let (mut snapshot, before) = fixture(&["removed"]);
            change_report(&mut snapshot, |report| {
                *report.pointer_mut(pointer).unwrap() = value
            });
            rejected(&snapshot, &before);
        }
        let (mut snapshot, before) = fixture(&["removed"]);
        change_report(&mut snapshot, |report| {
            let duplicate = report["changes"][0].clone();
            report["changes"].as_array_mut().unwrap().push(duplicate);
        });
        rejected(&snapshot, &before);
    }

    #[test]
    fn rejects_missing_extra_or_mismatched_artifacts() {
        for (field, value) in [("sha256", json!("0".repeat(64))), ("bytes", json!(0))] {
            let (mut snapshot, before) = fixture(&["removed"]);
            change_report(&mut snapshot, |report| {
                report["artifacts"]["removed/model.brep"][field] = value
            });
            rejected(&snapshot, &before);
        }
        for name in ["diff/diff.json", "diff/removed/model.stl"] {
            let (mut snapshot, before) = fixture(&["removed"]);
            snapshot.artifacts.retain(|file| file.name != name);
            rejected(&snapshot, &before);
        }
        for name in [
            "diff/extra.glb",
            "comparison/parts.json",
            "diff/removed/model.brep",
        ] {
            let (mut snapshot, before) = fixture(&["removed"]);
            snapshot.artifacts.push(artifact(name, vec![]));
            rejected(&snapshot, &before);
        }
        let (mut snapshot, before) = fixture(&["removed"]);
        change_report(&mut snapshot, |report| report["changes"] = json!([]));
        rejected(&snapshot, &before);
        let (mut snapshot, before) = fixture(&["removed"]);
        change_report(&mut snapshot, |report| {
            report["artifacts"]
                .as_object_mut()
                .unwrap()
                .remove("removed/model.brep");
        });
        rejected(&snapshot, &before);
        let (mut snapshot, before) = fixture(&[]);
        change_report(&mut snapshot, |report| {
            report["artifacts"]["added/model.brep"] = json!({"bytes":0,"sha256":"unused"})
        });
        rejected(&snapshot, &before);
    }

    #[test]
    fn rejects_empty_region_payloads_even_with_consistent_descriptors() {
        for format in ["brep", "stl"] {
            let (mut snapshot, before) = fixture(&["removed"]);
            let path = format!("removed/model.{format}");
            let name = format!("diff/{path}");
            let file = snapshot
                .artifacts
                .iter_mut()
                .find(|file| file.name == name)
                .unwrap();
            *file = artifact(&name, vec![]);
            let descriptor = json!({"sha256":file.sha256,"bytes":0});
            change_report(&mut snapshot, |report| {
                report["artifacts"][&path] = descriptor;
            });
            rejected(&snapshot, &before);
        }
    }

    #[test]
    fn rejects_glb_with_wrong_embedded_identity_units_or_external_content() {
        for (pointer, value) in [
            (
                "/asset/extras/identity/kind",
                json!("part-comparison-region"),
            ),
            ("/asset/extras/identity/region_id", json!("added")),
            ("/asset/extras/identity/part_id", json!("other")),
            ("/asset/extras/identity/before_preview_id", json!("other")),
            ("/asset/extras/identity/after_preview_id", json!("other")),
            ("/asset/extras/cad_units", json!("m")),
            ("/asset/extras/gltf_units", json!("mm")),
            ("/asset/extras/cad_up_axis", json!("Y")),
            ("/asset/extras/gltf_up_axis", json!("Z")),
            ("/asset/extras/cad_to_gltf", json!("identity")),
            ("/buffers/0/byteLength", json!(5)),
        ] {
            let (mut snapshot, before) = fixture(&["removed"]);
            let mut document = glb_document("removed", &before, &snapshot.identity);
            *document.pointer_mut(pointer).unwrap() = value;
            replace_glb(&mut snapshot, glb(&document));
            rejected(&snapshot, &before);
        }
        for field in ["images", "extensionsUsed", "extensionsRequired"] {
            let (mut snapshot, before) = fixture(&["removed"]);
            let mut document = glb_document("removed", &before, &snapshot.identity);
            document[field] = json!(["unsupported"]);
            replace_glb(&mut snapshot, glb(&document));
            rejected(&snapshot, &before);
        }
        let (mut snapshot, before) = fixture(&["removed"]);
        let mut document = glb_document("removed", &before, &snapshot.identity);
        document["buffers"][0]["uri"] = json!("external.bin");
        replace_glb(&mut snapshot, glb(&document));
        rejected(&snapshot, &before);
    }

    #[test]
    fn rejects_malformed_region_glb_container() {
        for offset in [0, 4, 8, 12, 16] {
            let (mut snapshot, before) = fixture(&["removed"]);
            let mut bytes = glb(&glb_document("removed", &before, &snapshot.identity));
            bytes[offset] ^= 1;
            replace_glb(&mut snapshot, bytes);
            rejected(&snapshot, &before);
        }
        let (mut snapshot, before) = fixture(&["removed"]);
        replace_glb(&mut snapshot, b"glTF".to_vec());
        rejected(&snapshot, &before);
        // Keep the total header valid so this reaches the BIN chunk bounds check.
        let (mut snapshot, before) = fixture(&["removed"]);
        let mut bytes = glb(&glb_document("removed", &before, &snapshot.identity));
        bytes.pop();
        let length = bytes.len() as u32;
        bytes[8..12].copy_from_slice(&length.to_le_bytes());
        replace_glb(&mut snapshot, bytes);
        rejected(&snapshot, &before);
    }
}
