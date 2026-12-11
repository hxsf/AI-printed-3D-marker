use super::*;

#[derive(Clone)]
struct LegacyFixture {
    candidate: Value,
    base: Value,
    files: Vec<(String, Vec<u8>)>,
    base_files: Vec<(String, Vec<u8>)>,
}

fn sample_archive(variant: &str, api_id: &str) -> (Value, Vec<(String, Vec<u8>)>) {
    let directory = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("artifacts/cad-sample")
        .join(variant);
    let manifest_bytes = fs::read(directory.join("manifest.json")).unwrap();
    let manifest: Value = serde_json::from_slice(&manifest_bytes).unwrap();
    let mut files = vec![("manifest.json".to_owned(), manifest_bytes)];
    files.extend(
        manifest["artifacts"]
            .as_object()
            .unwrap()
            .keys()
            .map(|name| (name.clone(), fs::read(directory.join(name)).unwrap())),
    );
    let mut preview = json!({"id":api_id,"session_id":"binding-session",
        "cad_identity":manifest["identity"],
        "geometry_refs":[{"kind":"part","entity_id":manifest["identity"]["part_id"]}]});
    resign(&mut preview, &mut files);
    (preview, files)
}

fn bytes<'a>(files: &'a [(String, Vec<u8>)], name: &str) -> &'a [u8] {
    &files.iter().find(|(path, _)| path == name).unwrap().1
}

fn put(files: &mut Vec<(String, Vec<u8>)>, name: &str, content: Vec<u8>) {
    if let Some((_, existing)) = files.iter_mut().find(|(path, _)| path == name) {
        *existing = content;
    } else {
        files.push((name.to_owned(), content));
    }
}

fn mutate_json(files: &mut Vec<(String, Vec<u8>)>, name: &str, mutate: impl FnOnce(&mut Value)) {
    let mut value: Value = serde_json::from_slice(bytes(files, name)).unwrap();
    mutate(&mut value);
    put(files, name, serde_json::to_vec(&value).unwrap());
}

// Re-sign only the test's in-memory archive, never the checked-in CAD fixtures.
fn resign(preview: &mut Value, files: &mut Vec<(String, Vec<u8>)>) {
    let inventory: serde_json::Map<String, Value> = files
        .iter()
        .filter(|(name, _)| name != "manifest.json")
        .map(|(name, content)| {
            (
                name.clone(),
                json!({"sha256":hash(content),"bytes":content.len()}),
            )
        })
        .collect();
    mutate_json(files, "manifest.json", |manifest| {
        manifest["artifacts"] = inventory.into()
    });
    preview["snapshot"] = json!({"manifest_sha256":hash(bytes(files,"manifest.json")),
        "artifacts":files.iter().map(|(name,content)| json!({"name":name,
            "sha256":hash(content),"byte_length":content.len()})).collect::<Vec<_>>()});
}

impl LegacyFixture {
    fn new() -> Self {
        let (base, base_files) = sample_archive("a-countersink", "api-root");
        let (mut candidate, mut files) = sample_archive("b-counterbore", "api-child");
        candidate["base_preview_id"] = base["id"].clone();
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("artifacts/cad-sample/diff");
        let report_bytes = fs::read(root.join("diff.json")).unwrap();
        let report: Value = serde_json::from_slice(&report_bytes).unwrap();
        for name in report["artifacts"].as_object().unwrap().keys() {
            put(
                &mut files,
                &format!("diff/{name}"),
                fs::read(root.join(name)).unwrap(),
            );
        }
        put(&mut files, "diff/diff.json", report_bytes);
        resign(&mut candidate, &mut files);
        Self {
            candidate,
            base,
            files,
            base_files,
        }
    }

    fn id(&self) -> String {
        let digest = self
            .files
            .iter()
            .find(|(name, _)| name == "diff/diff.json")
            .map(|(_, content)| hash(content))
            .unwrap_or_else(|| "0".repeat(64));
        format!("legacy-diff:{digest}:solid-difference-1")
    }

    fn binding(&self) -> Result<Value> {
        legacy_comparison_binding(
            &self.candidate,
            &self.base,
            &self.files,
            &self.base_files,
            &self.id(),
            "fan-seat",
            "removed",
        )
    }

    fn report(&mut self, mutate: impl FnOnce(&mut Value)) {
        mutate_json(&mut self.files, "diff/diff.json", mutate);
        resign(&mut self.candidate, &mut self.files);
    }

    fn region_glb(&mut self, mutate: impl FnOnce(&mut Value)) {
        let original = bytes(&self.files, "diff/removed/model.glb");
        let size = u32::from_le_bytes(original[12..16].try_into().unwrap()) as usize;
        let mut document: Value = serde_json::from_slice(&original[20..20 + size]).unwrap();
        mutate(&mut document);
        let mut document = serde_json::to_vec(&document).unwrap();
        while !document.len().is_multiple_of(4) {
            document.push(b' ');
        }
        let remainder = &original[20 + size..];
        let mut updated = b"glTF".to_vec();
        updated.extend_from_slice(&2u32.to_le_bytes());
        updated.extend_from_slice(&((20 + document.len() + remainder.len()) as u32).to_le_bytes());
        updated.extend_from_slice(&(document.len() as u32).to_le_bytes());
        updated.extend_from_slice(b"JSON");
        updated.extend_from_slice(&document);
        updated.extend_from_slice(remainder);
        let descriptor = json!({"sha256":hash(&updated),"bytes":updated.len()});
        put(&mut self.files, "diff/removed/model.glb", updated);
        self.report(|report| report["artifacts"]["removed/model.glb"] = descriptor);
    }
}

fn rejected(result: Result<Value>) {
    let error = result.unwrap_err();
    assert_eq!(error.status, 422, "{}", error.message);
    assert_eq!(error.code, "bad_input", "{}", error.message);
}

#[test]
fn legacy_section_accepts_frozen_old_region_without_embedded_part_id() {
    let fixture = LegacyFixture::new();
    assert_ne!(
        fixture.base["id"],
        fixture.base["cad_identity"]["preview_id"]
    );
    assert_ne!(
        fixture.candidate["id"],
        fixture.candidate["cad_identity"]["preview_id"]
    );
    let region = bytes(&fixture.files, "diff/removed/model.glb");
    let size = u32::from_le_bytes(region[12..16].try_into().unwrap()) as usize;
    let document: Value = serde_json::from_slice(&region[20..20 + size]).unwrap();
    assert!(
        document["asset"]["extras"]["identity"]
            .get("part_id")
            .is_none()
    );
    assert_eq!(
        fixture.binding().unwrap(),
        json!({
        "comparison_id":fixture.id(),"part_id":"fan-seat","side":"removed",
        "report_sha256":hash(bytes(&fixture.files,"diff/diff.json")),
        "region_sha256":hash(bytes(&fixture.files,"diff/removed/model.brep")),
        "before":fixture.base["cad_identity"],"after":fixture.candidate["cad_identity"]})
    );
    let mut explicit = fixture.clone();
    explicit.region_glb(|document| {
        document["asset"]["extras"]["identity"]["part_id"] = json!("fan-seat")
    });
    explicit.binding().unwrap();
}

#[test]
fn legacy_section_rejects_wrong_request_pair_and_session() {
    let fixture = LegacyFixture::new();
    let comparison_id = fixture.id();
    let wrong_change_id = comparison_id.replace("solid-difference-1", "solid-difference-2");
    for (id, part, side) in [
        ("solid-difference-1", "fan-seat", "removed"),
        (
            "legacy-diff:wrong:solid-difference-1",
            "fan-seat",
            "removed",
        ),
        (wrong_change_id.as_str(), "fan-seat", "removed"),
        (comparison_id.as_str(), "other", "removed"),
        (comparison_id.as_str(), "fan-seat", "added"),
        (comparison_id.as_str(), "fan-seat", "../removed"),
    ] {
        rejected(legacy_comparison_binding(
            &fixture.candidate,
            &fixture.base,
            &fixture.files,
            &fixture.base_files,
            id,
            part,
            side,
        ));
    }
    for field in ["session_id", "base_preview_id"] {
        let mut changed = fixture.clone();
        changed.candidate[field] = json!("different");
        rejected(changed.binding());
    }
    let mut changed = fixture.clone();
    changed.candidate["base_preview_id"] = changed.base["cad_identity"]["preview_id"].clone();
    rejected(changed.binding());
    for (pointer, value) in [
        ("/before/geometry_sha256", json!("wrong")),
        ("/after/version", json!("wrong")),
    ] {
        let mut changed = fixture.clone();
        changed.report(|report| *report.pointer_mut(pointer).unwrap() = value);
        rejected(changed.binding());
    }
    let mut changed = fixture;
    mutate_json(&mut changed.files, "manifest.json", |manifest| {
        manifest["base_preview_id"] = json!("api-root")
    });
    resign(&mut changed.candidate, &mut changed.files);
    rejected(changed.binding());
}

#[test]
fn legacy_section_rejects_missing_empty_and_corrupt_archive_assets() {
    let fixture = LegacyFixture::new();
    for name in [
        "manifest.json",
        "diff/diff.json",
        "diff/removed/model.brep",
        "diff/removed/model.glb",
        "diff/removed/model.stl",
        "geometry-index.json",
    ] {
        let mut changed = fixture.clone();
        changed.files.retain(|(path, _)| path != name);
        rejected(changed.binding());
    }
    for name in ["diff/removed/model.brep", "diff/removed/model.stl"] {
        let mut changed = fixture.clone();
        put(&mut changed.files, name, vec![]);
        let relative = name.strip_prefix("diff/").unwrap();
        changed
            .report(|report| report["artifacts"][relative] = json!({"sha256":hash(&[]),"bytes":0}));
        rejected(changed.binding());
    }
    let mut changed = fixture.clone();
    put(
        &mut changed.files,
        "diff/removed/model.brep",
        b"different bytes".to_vec(),
    );
    rejected(changed.binding());
    let mut changed = fixture.clone();
    changed
        .base_files
        .iter_mut()
        .find(|(name, _)| name == "model.brep")
        .unwrap()
        .1
        .push(0);
    rejected(changed.binding());
    let mut changed = fixture.clone();
    changed.candidate["snapshot"]["manifest_sha256"] = json!("wrong");
    rejected(changed.binding());
    let mut changed = fixture.clone();
    changed.candidate["snapshot"]["artifacts"][0]["byte_length"] = json!(0);
    rejected(changed.binding());
    let mut changed = fixture.clone();
    changed.report(|report| {
        report["artifacts"]
            .as_object_mut()
            .unwrap()
            .remove("removed/model.brep");
    });
    rejected(changed.binding());
    let mut changed = fixture;
    mutate_json(&mut changed.files, "manifest.json", |manifest| {
        manifest["artifacts"]
            .as_object_mut()
            .unwrap()
            .remove("diff/removed/model.brep");
    });
    // Update the persisted manifest binding without restoring the omitted inventory entry.
    let manifest_hash = hash(bytes(&changed.files, "manifest.json"));
    let manifest_len = bytes(&changed.files, "manifest.json").len();
    changed.candidate["snapshot"]["manifest_sha256"] = json!(manifest_hash);
    for entry in changed.candidate["snapshot"]["artifacts"]
        .as_array_mut()
        .unwrap()
    {
        if entry["name"] == "manifest.json" {
            entry["sha256"] = json!(manifest_hash);
            entry["byte_length"] = json!(manifest_len);
        }
    }
    rejected(changed.binding());
}

#[test]
fn legacy_section_requires_single_root_indices_and_supported_regions() {
    let fixture = LegacyFixture::new();
    for change_base in [false, true] {
        let mut changed = fixture.clone();
        let (preview, files) = if change_base {
            (&mut changed.base, &mut changed.base_files)
        } else {
            (&mut changed.candidate, &mut changed.files)
        };
        mutate_json(files, "geometry-index.json", |index| {
            index["parts"] = json!(["first", "second"])
        });
        resign(preview, files);
        rejected(changed.binding());
    }
    let mut changed = fixture.clone();
    changed.candidate["geometry_refs"]
        .as_array_mut()
        .unwrap()
        .push(json!({"kind":"part","entity_id":"other"}));
    rejected(changed.binding());
    let mut changed = fixture.clone();
    put(&mut changed.files, "comparison/parts.json", b"{}".to_vec());
    resign(&mut changed.candidate, &mut changed.files);
    rejected(changed.binding());
    for (pointer, value) in [
        ("/changes/0/regions/removed", Value::Null),
        ("/changes/0/regions/removed/brep", json!("../model.brep")),
        ("/changes/0/location_status", json!("unpaired")),
    ] {
        let mut changed = fixture.clone();
        changed.report(|report| *report.pointer_mut(pointer).unwrap() = value);
        rejected(changed.binding());
    }
    let mut changed = fixture;
    changed.report(|report| {
        let duplicate = report["changes"][0].clone();
        report["changes"].as_array_mut().unwrap().push(duplicate);
    });
    rejected(changed.binding());
}

#[test]
fn legacy_missing_part_compatibility_does_not_accept_null_wrong_identity_or_units() {
    let fixture = LegacyFixture::new();
    for value in [Value::Null, json!("other")] {
        let mut changed = fixture.clone();
        changed.region_glb(|document| document["asset"]["extras"]["identity"]["part_id"] = value);
        rejected(changed.binding());
    }
    for (pointer, value) in [
        (
            "/asset/extras/identity/before_preview_id",
            json!("api-root"),
        ),
        (
            "/asset/extras/identity/after_preview_id",
            json!("other-cad"),
        ),
        ("/asset/extras/identity/region_id", json!("added")),
        (
            "/asset/extras/identity/kind",
            json!("part-comparison-region"),
        ),
        ("/asset/extras/cad_units", json!("m")),
        ("/asset/extras/gltf_up_axis", json!("Z")),
        ("/asset/extras/cad_to_gltf", json!("identity")),
    ] {
        let mut changed = fixture.clone();
        changed.region_glb(|document| *document.pointer_mut(pointer).unwrap() = value);
        rejected(changed.binding());
    }
}

#[test]
fn multipart_binding_keeps_its_existing_report_and_region_contract() {
    // This is a binding-only fixture: no assertion about synthetic part geometry.
    let fixture = LegacyFixture::new();
    let mut candidate = fixture.candidate;
    let mut base = fixture.base;
    let refs = json!([{"kind":"part","entity_id":"pose-block"},
        {"kind":"part","entity_id":"bored-plate"}]);
    candidate["geometry_refs"] = refs.clone();
    base["geometry_refs"] = refs;
    let brep = b"frozen multipart region BREP".to_vec();
    let glb = b"frozen multipart region GLB".to_vec();
    let report = json!({"schema":"cad-part-comparison/v1","comparison_id":"part-comparison-fixture",
        "before":base["cad_identity"],"after":candidate["cad_identity"],"parts":[
            {"part_id":"pose-block","pairing_status":"paired","regions":{"removed":null,"added":null}},
            {"part_id":"bored-plate","pairing_status":"paired","regions":{"removed":{
                "brep":"part-2/removed/model.brep","glb":"part-2/removed/model.glb"},"added":null}}],
        "artifacts":{"part-2/removed/model.brep":{"sha256":hash(&brep),"bytes":brep.len()},
            "part-2/removed/model.glb":{"sha256":hash(&glb),"bytes":glb.len()}}});
    let report_bytes = serde_json::to_vec(&report).unwrap();
    let mut files = vec![
        ("comparison/parts.json".to_owned(), report_bytes.clone()),
        (
            "comparison/part-2/removed/model.brep".to_owned(),
            brep.clone(),
        ),
        ("comparison/part-2/removed/model.glb".to_owned(), glb),
        (
            "diff/diff.json".to_owned(),
            b"unrelated legacy report is not consumed".to_vec(),
        ),
    ];
    let identity = candidate["cad_identity"].clone();
    assert_eq!(
        part_comparison_binding(
            &candidate,
            &base,
            &identity,
            &files,
            "part-comparison-fixture",
            "bored-plate",
            "removed"
        )
        .unwrap(),
        json!({
            "comparison_id":"part-comparison-fixture","part_id":"bored-plate","side":"removed",
            "report_sha256":hash(&report_bytes),"region_sha256":hash(&brep),
            "before":base["cad_identity"],"after":identity})
    );
    for (id, part, side) in [
        ("wrong", "bored-plate", "removed"),
        ("part-comparison-fixture", "pose-block", "removed"),
        ("part-comparison-fixture", "unknown", "removed"),
        ("part-comparison-fixture", "bored-plate", "added"),
    ] {
        rejected(part_comparison_binding(
            &candidate, &base, &identity, &files, id, part, side,
        ));
    }
    mutate_json(&mut files, "comparison/parts.json", |report| {
        let duplicate = report["parts"][1].clone();
        report["parts"].as_array_mut().unwrap().push(duplicate);
    });
    rejected(part_comparison_binding(
        &candidate,
        &base,
        &identity,
        &files,
        "part-comparison-fixture",
        "bored-plate",
        "removed",
    ));
}
