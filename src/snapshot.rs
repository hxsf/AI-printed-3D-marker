//! Binding validation for trusted `cad-sample-snapshot/v1` producers.
//! Hashes establish archive consistency, not CAD geometry semantics or producer honesty.
use crate::contract::{Entity, EntityKind, SnapshotInput};
use crate::store::{Error, Result};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};

pub struct Artifact {
    pub name: String,
    pub bytes: Vec<u8>,
    pub media_type: &'static str,
    pub sha256: String,
}

pub struct ValidatedSnapshot {
    pub manifest: Value,
    pub identity: Value,
    pub source_python: String,
    pub parameters: Value,
    pub geometry_refs: Vec<Entity>,
    pub artifacts: Vec<Artifact>,
}

const FILE_LIMIT: usize = 4 * 1024 * 1024;
const TOTAL_LIMIT: usize = 8 * 1024 * 1024;
const SOURCE_LIMIT: usize = 512 * 1024;

fn invalid(message: impl Into<String>) -> Error {
    Error::new(422, "invalid_snapshot", message)
}
fn mismatch(message: impl Into<String>) -> Error {
    Error::new(422, "snapshot_mismatch", message)
}
pub(crate) fn verify_source_inventory(
    sources: &BTreeMap<String, Vec<u8>>,
    source_sha256: &Value,
) -> Result<()> {
    let source_inventory_bytes = sources
        .get("inventory.json")
        .ok_or_else(|| invalid("Missing source inventory.json"))?;
    let source_inventory = json(source_inventory_bytes, "source inventory")?;
    let source_entries = object(&source_inventory, "source inventory")?;
    let expected_source_names: BTreeSet<&str> = source_entries
        .keys()
        .map(String::as_str)
        .chain(["inventory.json"])
        .collect();
    if source_entries.contains_key("inventory.json")
        || expected_source_names != sources.keys().map(String::as_str).collect()
    {
        return Err(mismatch("Source file set differs from inventory"));
    }
    // PR6 hashes Python json.dumps(inventory, sort_keys=True), not pretty inventory.json bytes.
    // This inventory shape has ASCII names, integer sizes and hex strings, so this is the exact encoding.
    let mut canonical_entries = Vec::new();
    for (name, entry) in source_entries.iter().collect::<BTreeMap<_, _>>() {
        safe_name(name)?;
        let fields = object(entry, "source inventory entry")?;
        if fields.keys().map(String::as_str).collect::<BTreeSet<_>>()
            != BTreeSet::from(["bytes", "sha256"])
        {
            return Err(invalid("Unsupported source inventory fields"));
        }
        verify_file(&sources[name], entry, name)?;
        canonical_entries.push(format!(
            "{}: {{\"bytes\": {}, \"sha256\": {}}}",
            serde_json::to_string(name).map_err(|_| invalid("Invalid source name"))?,
            number(&entry["bytes"], "source byte count")?,
            serde_json::to_string(&entry["sha256"])
                .map_err(|_| invalid("Invalid source digest"))?
        ));
    }
    let canonical_inventory = format!("{{{}}}", canonical_entries.join(", "));
    if hash(canonical_inventory.as_bytes()) != *source_sha256 {
        return Err(mismatch(
            "Source inventory does not match manifest source identity",
        ));
    }
    Ok(())
}

pub(crate) fn hash(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}
fn object<'a>(v: &'a Value, label: &str) -> Result<&'a Map<String, Value>> {
    v.as_object()
        .ok_or_else(|| invalid(format!("{label} must be an object")))
}
fn array<'a>(v: &'a Value, label: &str) -> Result<&'a Vec<Value>> {
    v.as_array()
        .ok_or_else(|| invalid(format!("{label} must be an array")))
}
fn string<'a>(v: &'a Value, label: &str) -> Result<&'a str> {
    v.as_str()
        .ok_or_else(|| invalid(format!("{label} must be a string")))
}
fn number(v: &Value, label: &str) -> Result<usize> {
    v.as_u64()
        .and_then(|x| usize::try_from(x).ok())
        .ok_or_else(|| invalid(format!("{label} must be a nonnegative integer")))
}
fn same(a: &Value, b: &Value, label: &str) -> Result<()> {
    if a != b {
        return Err(mismatch(format!("{label} mismatch")));
    }
    Ok(())
}
fn json(bytes: &[u8], label: &str) -> Result<Value> {
    serde_json::from_slice(bytes).map_err(|_| invalid(format!("Malformed {label} JSON")))
}
pub(crate) fn safe_name(name: &str) -> Result<()> {
    if name.is_empty()
        || name.len() > 200
        || !name.is_ascii()
        || name
            .split('/')
            .any(|part| part.is_empty() || part == "." || part == "..")
        || !name
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"_./-".contains(&c))
    {
        return Err(invalid("Archive names must be safe ASCII relative paths"));
    }
    Ok(())
}
fn local_id(name: &str) -> Result<()> {
    if name.is_empty()
        || name.len() > 100
        || !name.is_ascii()
        || !name
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c))
    {
        return Err(invalid(
            "Part and element IDs must be nonempty local ASCII identifiers",
        ));
    }
    Ok(())
}
fn decode(value: &str, limit: usize, total: &mut usize) -> Result<Vec<u8>> {
    if value.len() > limit.div_ceil(3) * 4 {
        return Err(invalid("Snapshot file exceeds its size limit"));
    }
    let bytes = STANDARD
        .decode(value)
        .map_err(|_| invalid("Invalid snapshot base64"))?;
    if bytes.len() > limit {
        return Err(invalid("Snapshot file exceeds its size limit"));
    }
    *total = total
        .checked_add(bytes.len())
        .ok_or_else(|| invalid("Snapshot size overflow"))?;
    if *total > TOTAL_LIMIT {
        return Err(invalid("Decoded snapshot exceeds 8 MiB"));
    }
    Ok(bytes)
}
pub(crate) fn verify_file(bytes: &[u8], entry: &Value, name: &str) -> Result<()> {
    let digest = string(&entry["sha256"], "inventory sha256")?;
    if digest.len() != 64
        || !digest
            .bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
    {
        return Err(invalid("Inventory digest must be lowercase SHA-256"));
    }
    if number(&entry["bytes"], "inventory byte count")? != bytes.len() || digest != hash(bytes) {
        return Err(mismatch(format!(
            "Archive bytes do not match manifest: {name}"
        )));
    }
    Ok(())
}
fn media_type(name: &str) -> &'static str {
    match name.rsplit('.').next() {
        Some("glb") => "model/gltf-binary",
        Some("stl") => "model/stl",
        Some("json") => "application/json",
        Some("svg") => "image/svg+xml",
        Some("step") => "model/step",
        Some("py" | "txt") => "text/plain; charset=utf-8",
        _ => "application/octet-stream",
    }
}
fn artifact(name: String, bytes: Vec<u8>) -> Artifact {
    Artifact {
        media_type: media_type(&name),
        sha256: hash(&bytes),
        name,
        bytes,
    }
}

pub fn validate(input: SnapshotInput) -> Result<ValidatedSnapshot> {
    validate_inner(input, None)
}

/// Borrow immutable bytes from either the pinned offline example or a claimed job.
pub struct StagedStep<'a>(&'a [u8]);

impl<'a> StagedStep<'a> {
    pub const MAX_BYTES: usize = SOURCE_LIMIT;

    pub(crate) fn claimed(bytes: &'a [u8], digest: &str) -> Result<Self> {
        if bytes.is_empty() || bytes.len() > Self::MAX_BYTES || hash(bytes) != digest {
            return Err(mismatch("Staged STEP bytes changed"));
        }
        Ok(Self(bytes))
    }

    pub fn public_sample(bytes: &'a [u8]) -> Result<Self> {
        const PUBLIC_A: &str = "fd840fb8bbd4794e96b1ae726d15f66b3df6daf4038670751054d334502c68ac";
        if bytes.len() > Self::MAX_BYTES || hash(bytes) != PUBLIC_A {
            return Err(invalid("Expected the bounded public STEP fixture"));
        }
        Ok(Self(bytes))
    }
}

// Only the local trusted producer has both the original staged bytes and
// their derivatives. Never dispatch on a flag from the HTTP preview body.
pub(crate) fn validate_step(
    input: SnapshotInput,
    staged: StagedStep<'_>,
) -> Result<ValidatedSnapshot> {
    if !input.source_files.is_empty() {
        return Err(invalid("Frozen STEP must not include program source"));
    }
    validate_inner(input, Some(Frozen::Step(staged.0)))
}

enum Frozen<'a> {
    Step(&'a [u8]),
    Fcstd(&'a [u8]),
    BoxCopy(&'a Value),
}

pub(crate) fn validate_box_copy(
    input: SnapshotInput,
    parent: &crate::fcstd_box::Target,
    edit: &Value,
) -> Result<ValidatedSnapshot> {
    if !input.source_files.is_empty() {
        return Err(invalid("Imported FCStd has no program source"));
    }
    let snapshot = validate_inner(input, Some(Frozen::BoxCopy(edit)))?;
    if snapshot.parameters != parent.expected_parameters(edit)? {
        return Err(mismatch("Only the selected box dimension may change"));
    }
    Ok(snapshot)
}

pub(crate) fn validate_fcstd(input: SnapshotInput, staged: &[u8]) -> Result<ValidatedSnapshot> {
    if !input.source_files.is_empty() || staged.is_empty() || staged.len() > 1024 * 1024 {
        return Err(invalid("FCStd requires an immutable data-only origin"));
    }
    validate_inner(input, Some(Frozen::Fcstd(staged)))
}

fn validate_inner(input: SnapshotInput, frozen: Option<Frozen<'_>>) -> Result<ValidatedSnapshot> {
    if input.artifacts.len() + input.source_files.len() + 1 > 128 {
        return Err(invalid("Snapshot has more than 128 files"));
    }
    let mut total = 0;
    let manifest_bytes = decode(&input.manifest_base64, 128 * 1024, &mut total)?;
    let manifest = json(&manifest_bytes, "manifest")?;
    if manifest["schema"] != "cad-sample-snapshot/v1" {
        return Err(invalid("Unsupported snapshot profile"));
    }
    let identity = manifest["identity"].clone();
    let identity_object = object(&identity, "identity")?;
    let identity_keys: BTreeSet<&str> = identity_object.keys().map(String::as_str).collect();
    let expected_keys = BTreeSet::from([
        "geometry_sha256",
        "model_uid",
        "part_id",
        "preview_id",
        "version",
    ]);
    if identity_keys != expected_keys {
        return Err(invalid("Incomplete or unsupported CAD identity"));
    }
    for key in expected_keys {
        let value = string(&identity[key], key)?;
        if value.trim().is_empty() || value.len() > 256 {
            return Err(invalid("Invalid CAD identity field"));
        }
    }
    let part_id = string(&identity["part_id"], "part_id")?;
    local_id(part_id)?;
    let parameters = manifest["parameters"].clone();
    object(&parameters, "parameters")?;
    if manifest["units"]["CAD"] != "mm"
        || manifest["units"]["STL"] != "mm"
        || manifest["units"]["GLB"] != "m"
        || parameters["units"] != "mm"
    {
        return Err(invalid(
            "This snapshot profile requires CAD/STL mm and GLB m",
        ));
    }
    if frozen.is_none()
        && (manifest["source"]["path"] != "../source"
            || matches!(
                manifest["source"]["kind"].as_str(),
                Some("frozen_step" | "frozen_fcstd")
            )
            || identity["version"] == "fcstd-frozen-v1")
    {
        return Err(invalid("Unsupported source bundle location"));
    }
    if manifest.get("base_preview_id").is_none() {
        return Err(invalid(
            "Manifest must declare base_preview_id, using null for the first snapshot",
        ));
    }
    if !manifest["base_preview_id"].is_null() {
        let base = string(&manifest["base_preview_id"], "base_preview_id")?;
        if base.is_empty() || base.len() > 256 {
            return Err(invalid("Invalid CAD base preview ID"));
        }
    }
    let inventory = object(&manifest["artifacts"], "artifact inventory")?;
    if inventory.keys().collect::<BTreeSet<_>>() != input.artifacts.keys().collect::<BTreeSet<_>>()
    {
        return Err(mismatch("Artifact set differs from manifest"));
    }
    for required in [
        "model.glb",
        "model.stl",
        "model.brep",
        "geometry-index.json",
    ] {
        if !inventory.contains_key(required) {
            return Err(invalid(format!("Missing required artifact: {required}")));
        }
    }
    let mut files = BTreeMap::new();
    for (name, encoded) in input.artifacts {
        safe_name(&name)?;
        if name == "manifest.json" || name.starts_with("source/") {
            return Err(invalid("Artifact collides with reserved archive path"));
        }
        let limit = if name == "geometry-index.json" {
            1024 * 1024
        } else {
            FILE_LIMIT
        };
        let bytes = decode(&encoded, limit, &mut total)?;
        verify_file(&bytes, &inventory[&name], &name)?;
        files.insert(name, bytes);
    }
    if hash(&files["model.brep"]) != identity["geometry_sha256"] {
        return Err(mismatch("BREP bytes do not match CAD geometry identity"));
    }
    let mut sources = BTreeMap::new();
    for (name, encoded) in input.source_files {
        safe_name(&name)?;
        let bytes = decode(&encoded, SOURCE_LIMIT, &mut total)?;
        sources.insert(name, bytes);
    }
    let source_python = if let Some(Frozen::Step(staged)) = frozen {
        let digest = hash(staged);
        let source = serde_json::json!({
            "kind":"frozen_step", "path":"origin.step", "sha256":digest,
            "byte_length":staged.len(), "read_only":true
        });
        if !manifest["base_preview_id"].is_null()
            || manifest["source"] != source
            || parameters != serde_json::json!({"units":"mm"})
            || identity["model_uid"] != format!("step-{digest}")
            || identity["version"] != "step-frozen-v1"
            || identity["preview_id"] != format!("step-{}", hash(&files["model.brep"]))
            || part_id != "solid"
            || files.len() != 5
            || files.get("origin.step").map(Vec::as_slice) != Some(staged)
        {
            return Err(mismatch("Frozen STEP does not match its staged origin"));
        }
        String::new()
    } else if let Some(Frozen::Fcstd(staged)) = frozen {
        let source = serde_json::json!({
            "kind":"frozen_fcstd", "path":"origin.FCStd", "sha256":hash(staged),
            "byte_length":staged.len(), "read_only":true
        });
        if !manifest["base_preview_id"].is_null()
            || manifest.get("box_edit").is_some()
            || manifest["source"] != source
            || identity["version"] != "fcstd-frozen-v1"
            || identity["preview_id"] != format!("fcstd-{}", hash(&files["model.brep"]))
            || files.len() != 5
            || files.get("origin.FCStd").map(Vec::as_slice) != Some(staged)
        {
            return Err(mismatch("FCStd does not match its frozen attachment"));
        }
        String::new()
    } else if let Some(Frozen::BoxCopy(edit)) = frozen {
        let bytes = files
            .get("model.FCStd")
            .ok_or_else(|| mismatch("Missing box copy"))?;
        let digest = hash(bytes);
        let source = serde_json::json!({"kind":"frozen_fcstd", "path":"model.FCStd","sha256":digest,
            "byte_length":bytes.len(), "read_only":true});
        if files.len() != 5
            || bytes.is_empty()
            || bytes.len() > 1024 * 1024
            || identity["version"] != "fcstd-frozen-v1"
            || identity["preview_id"] != format!("fcstd-{digest}")
            || manifest["source"] != source
            || manifest["box_edit"] != *edit
            || manifest["base_preview_id"] != edit["base"]
            || digest == edit["parent_sha256"]
        {
            return Err(mismatch("Unbound FCStd copy"));
        }
        String::new()
    } else {
        verify_source_inventory(&sources, &manifest["source"]["sha256"])?;
        let source_python = String::from_utf8(
            sources
                .get("model.py")
                .ok_or_else(|| invalid("Missing source model.py"))?
                .clone(),
        )
        .map_err(|_| invalid("model.py must be UTF-8"))?;
        if source_python.trim().is_empty() || source_python.len() > 262_144 {
            return Err(invalid("Invalid model.py size"));
        }
        source_python
    };
    let index = json(&files["geometry-index.json"], "geometry index")?;
    let parts = indexed_parts(&index, part_id)?;
    if let Some(Frozen::Fcstd(_) | Frozen::BoxCopy(_)) = frozen {
        let labels = object(&parameters["part_labels"], "part labels")?;
        if let Some(boxes) = parameters.get("boxes") {
            let boxes = object(boxes, "box dimensions")?;
            if boxes.keys().map(String::as_str).collect::<BTreeSet<_>>() != parts
                || boxes.values().any(|b| {
                    b.as_object().is_none_or(|o| o.len() != 4)
                        || ["Length", "Width", "Height"]
                            .iter()
                            .any(|k| b[*k].as_f64().is_none_or(|n| !(0.1..=1000.).contains(&n)))
                        || b["xyz_mm"].as_array().is_none_or(|xyz| {
                            xyz.len() != 3
                                || xyz
                                    .iter()
                                    .any(|n| n.as_f64().is_none_or(|n| n.abs() > 10000.))
                        })
                })
            {
                return Err(mismatch("Invalid FCStd box parameters"));
            }
        }
        if parts.len() > 8
            || parameters.as_object().unwrap().len()
                != 2 + usize::from(parameters.get("boxes").is_some())
            || labels.keys().map(String::as_str).collect::<BTreeSet<_>>() != parts
            || labels.values().any(|v| {
                v.as_str().is_none_or(|s| {
                    s.is_empty() || s.chars().count() > 100 || s.chars().any(char::is_control)
                })
            })
        {
            return Err(mismatch("FCStd names do not match the saved solids"));
        }
    }
    if matches!(frozen, Some(Frozen::Step(_))) && index.get("parts").is_some() {
        return Err(invalid("A STEP origin must contain one solid"));
    }
    let entries = validate_index(&index, &identity, &files["model.stl"], &parts)?;
    validate_glb(&files["model.glb"], &identity, &entries)?;
    let mut geometry_refs: Vec<_> = parts
        .iter()
        .map(|id| Entity {
            kind: EntityKind::Part,
            entity_id: (*id).to_owned(),
        })
        .collect();
    for entry in &entries {
        geometry_refs.push(Entity {
            kind: if entry.kind == "face" {
                EntityKind::Face
            } else {
                EntityKind::Edge
            },
            entity_id: format!(
                "{}/{}",
                entry.reference["part_id"].as_str().unwrap(),
                entry.element_id
            ),
        });
    }
    // Any convenience reference files remain exact copies of an indexed reference.
    for (name, bytes) in &files {
        if name.starts_with("references/") && name.ends_with(".json") {
            let reference = json(bytes, "reference")?;
            if !entries.iter().any(|entry| entry.reference == reference) {
                return Err(mismatch(format!(
                    "Reference file is not in this geometry index: {name}"
                )));
            }
        }
    }
    crate::store::validate_stl(&files["model.stl"])?;
    let mut artifacts = vec![artifact("manifest.json".to_owned(), manifest_bytes)];
    artifacts.extend(files.into_iter().map(|(name, bytes)| artifact(name, bytes)));
    artifacts.extend(
        sources
            .into_iter()
            .map(|(name, bytes)| artifact(format!("source/{name}"), bytes)),
    );
    Ok(ValidatedSnapshot {
        manifest,
        identity,
        source_python,
        parameters,
        geometry_refs,
        artifacts,
    })
}

struct IndexEntry {
    kind: &'static str,
    element_id: String,
    reference: Value,
    node: usize,
    count: usize,
}

fn indexed_parts<'a>(index: &'a Value, root: &'a str) -> Result<BTreeSet<&'a str>> {
    let Some(value) = index.get("parts") else {
        return Ok(BTreeSet::from([root]));
    };
    let values = array(value, "parts")?;
    if !(2..=128).contains(&values.len()) {
        return Err(invalid("Multipart index requires 2–128 named parts"));
    }
    let mut parts = BTreeSet::new();
    for value in values {
        let part = string(value, "part ID")?;
        local_id(part)?;
        if part == root || !parts.insert(part) {
            return Err(invalid(
                "Multipart part IDs must be unique and distinct from the root ID",
            ));
        }
    }
    Ok(parts)
}

// Check a host preview with the same mesh, face ownership and CAD references
// as a formal snapshot. No source, document or user-supplied program is imported.
#[cfg(feature = "pcb-inspect")]
pub(crate) fn validate_trial_mesh(
    identity: &Value,
    index: &[u8],
    stl: &[u8],
    glb: &[u8],
    imported_parent: Option<&Value>,
) -> Result<Value> {
    let index = json(index, "geometry index")?;
    let (root, expected): (&str, &[&str]) = match identity["model_uid"].as_str() {
        Some("public-freecad-pcb") => ("pcb-assembly", &["Board", "Panel", "Housing"]),
        Some("public-review-fixture-r1") => ("fixture-assembly", &["base", "left", "right"]),
        Some("public-freecad-partdesign")
            if identity["version"] == "partdesign-v2" && index.get("parts").is_none() =>
        {
            ("Body", &["Body"])
        }
        Some(uid)
            if imported_parent.is_some_and(|root| {
                root["model_uid"] == uid
                    && root["version"] == "rect-pocket-v1"
                    && root["part_id"] == "Body"
                    && root["preview_id"] != identity["preview_id"]
                    && root["geometry_sha256"] != identity["geometry_sha256"]
            }) && identity["version"] == "rect-pocket-v2"
                && index.get("parts").is_none() =>
        {
            ("Body", &["Body"])
        }
        _ => return Err(invalid("Unsupported trial model")),
    };
    let parts = indexed_parts(&index, root)?;
    if identity["part_id"] != root || parts != expected.iter().copied().collect() {
        return Err(invalid("Unexpected fixture parts"));
    }
    crate::store::validate_stl(stl)?;
    let entries = validate_index(&index, identity, stl, &parts)?;
    validate_glb(glb, identity, &entries)?;
    Ok(index)
}

fn validate_index(
    index: &Value,
    identity: &Value,
    stl: &[u8],
    parts: &BTreeSet<&str>,
) -> Result<Vec<IndexEntry>> {
    if index["schema"] != "cad-geometry-index/v1" || index["units"] != "mm" {
        return Err(invalid("Unsupported geometry index profile"));
    }
    let coordinates = string(&index["coordinate_system"], "coordinate_system")?;
    if !matches!(
        coordinates,
        "right-handed CAD XYZ" | "right-handed CAD XYZ; plate bottom Z=0; top Z=6"
    ) {
        return Err(invalid("Unsupported geometry index coordinate system"));
    }
    same(&index["identity"], identity, "Geometry index identity")?;
    if stl.len() < 84 {
        return Err(invalid("Snapshot requires binary STL"));
    }
    let triangle_count = u32::from_le_bytes(
        stl[80..84]
            .try_into()
            .map_err(|_| invalid("Invalid STL header"))?,
    ) as usize;
    if triangle_count == 0
        || triangle_count
            .checked_mul(50)
            .and_then(|x| x.checked_add(84))
            != Some(stl.len())
    {
        return Err(invalid("Binary STL triangle count/length mismatch"));
    }
    let mut entries = Vec::new();
    let mut ids = BTreeSet::new();
    let mut nodes = BTreeSet::new();
    let mut triangle_end = 0usize;
    for (kind, key) in [("face", "faces"), ("edge", "edges")] {
        let mut covered_parts = BTreeSet::new();
        let rows = array(&index[key], key)?;
        if rows.is_empty() || rows.len() > 10_000 {
            return Err(invalid("Invalid geometry index entry count"));
        }
        for (position, row) in rows.iter().enumerate() {
            let element_id = string(&row["element_id"], "element_id")?;
            local_id(element_id)?;
            let part = string(&row["reference"]["part_id"], "reference part ID")?;
            if !parts.contains(part) {
                return Err(mismatch("Indexed geometry references an undeclared part"));
            }
            covered_parts.insert(part);
            if !ids.insert((kind, element_id.to_owned())) {
                return Err(invalid("Duplicate indexed geometry reference"));
            }
            if number(&row["ordinal"], "ordinal")? != position + 1 {
                return Err(invalid(
                    "Geometry ordinals must be contiguous and one-based",
                ));
            }
            object(&row["description"], "geometry description")?;
            let mut expected = object(identity, "identity")?.clone();
            expected.insert("part_id".to_owned(), Value::String(part.to_owned()));
            expected.insert("kind".to_owned(), Value::String(kind.to_owned()));
            expected.insert(
                "element_id".to_owned(),
                Value::String(element_id.to_owned()),
            );
            let reference = Value::Object(expected);
            same(&row["reference"], &reference, "Indexed geometry reference")?;
            let node = number(&row["glb_node"], "glb_node")?;
            if !nodes.insert(node) {
                return Err(invalid(
                    "Multiple geometry entries reference the same GLB node",
                ));
            }
            let count = if kind == "face" {
                let start = number(&row["stl_triangle_start"], "stl_triangle_start")?;
                let count = number(&row["triangle_count"], "triangle_count")?;
                if start != triangle_end || count == 0 {
                    return Err(mismatch("STL face ranges must exactly partition the mesh"));
                }
                triangle_end = start
                    .checked_add(count)
                    .ok_or_else(|| invalid("STL triangle range overflow"))?;
                if triangle_end > triangle_count {
                    return Err(mismatch("Indexed face range exceeds STL mesh"));
                }
                count
            } else {
                let count = number(&row["segment_count"], "segment_count")?;
                if count == 0 {
                    return Err(invalid("Edge must contain at least one segment"));
                }
                count
            };
            entries.push(IndexEntry {
                kind,
                element_id: element_id.to_owned(),
                reference,
                node,
                count,
            });
        }
        if &covered_parts != parts {
            return Err(mismatch(
                "Each declared part must have indexed faces and edges",
            ));
        }
    }
    if triangle_end != triangle_count {
        return Err(mismatch("Geometry index does not cover all STL triangles"));
    }
    Ok(entries)
}

fn read_u32(bytes: &[u8], offset: usize) -> Result<usize> {
    let end = offset
        .checked_add(4)
        .ok_or_else(|| invalid("GLB offset overflow"))?;
    let slice = bytes
        .get(offset..end)
        .ok_or_else(|| invalid("Truncated GLB"))?;
    Ok(u32::from_le_bytes(
        slice
            .try_into()
            .map_err(|_| invalid("Truncated GLB integer"))?,
    ) as usize)
}
fn reject_features(v: &Value) -> Result<()> {
    match v {
        Value::Object(map) => {
            for (key, value) in map {
                if [
                    "uri",
                    "extensions",
                    "extensionsRequired",
                    "extensionsUsed",
                    "sparse",
                    "skins",
                    "animations",
                    "images",
                    "textures",
                ]
                .contains(&key.as_str())
                {
                    return Err(invalid("Unsupported external or extended GLB feature"));
                }
                reject_features(value)?;
            }
        }
        Value::Array(values) => {
            for value in values {
                reject_features(value)?;
            }
        }
        _ => {}
    }
    Ok(())
}
fn validate_glb(bytes: &[u8], identity: &Value, entries: &[IndexEntry]) -> Result<()> {
    if bytes.get(..4) != Some(b"glTF")
        || read_u32(bytes, 4)? != 2
        || read_u32(bytes, 8)? != bytes.len()
    {
        return Err(invalid("Invalid GLB header"));
    }
    let mut chunks = Vec::new();
    let mut offset = 12usize;
    while offset < bytes.len() {
        let size = read_u32(bytes, offset)?;
        let kind = bytes
            .get(offset + 4..offset + 8)
            .ok_or_else(|| invalid("Truncated GLB chunk"))?;
        let start = offset
            .checked_add(8)
            .ok_or_else(|| invalid("GLB size overflow"))?;
        let end = start
            .checked_add(size)
            .ok_or_else(|| invalid("GLB size overflow"))?;
        if size % 4 != 0 {
            return Err(invalid("Unaligned GLB chunk"));
        }
        chunks.push((
            kind,
            bytes
                .get(start..end)
                .ok_or_else(|| invalid("Truncated GLB chunk"))?,
        ));
        if chunks.len() > 2 {
            return Err(invalid("GLB must contain exactly JSON and BIN chunks"));
        }
        offset = end;
    }
    if chunks.len() != 2 || chunks[0].0 != b"JSON" || chunks[1].0 != b"BIN\0" {
        return Err(invalid("GLB must contain exactly JSON and BIN chunks"));
    }
    let document = json(chunks[0].1, "GLB document")?;
    reject_features(&document)?;
    if document["asset"]["version"] != "2.0" {
        return Err(invalid("Unsupported glTF version"));
    }
    let extras = &document["asset"]["extras"];
    same(&extras["identity"], identity, "GLB asset identity")?;
    for (field, expected) in [
        ("cad_units", "mm"),
        ("cad_up_axis", "Z"),
        ("gltf_units", "m"),
        ("gltf_up_axis", "Y"),
        ("cad_to_gltf", "(x, y, z) -> (x, z, -y) / 1000"),
    ] {
        if extras[field] != expected {
            return Err(mismatch("GLB units or coordinate transform mismatch"));
        }
    }
    let buffers = array(&document["buffers"], "GLB buffers")?;
    if buffers.len() != 1 {
        return Err(invalid("GLB requires one embedded buffer"));
    }
    let size = number(&buffers[0]["byteLength"], "GLB buffer size")?;
    let bin = chunks[1].1;
    if size > bin.len() || bin.len() - size > 3 {
        return Err(invalid("GLB embedded buffer length mismatch"));
    }
    let views = array(&document["bufferViews"], "GLB bufferViews")?;
    for view in views {
        if view["buffer"] != 0 || view.get("byteStride").is_some() || view["target"] != 34962 {
            return Err(invalid("Unsupported GLB buffer view"));
        }
        let start = optional_offset(view, "byteOffset")?;
        let length = number(&view["byteLength"], "GLB view length")?;
        if start % 4 != 0 || start.checked_add(length).is_none_or(|end| end > size) {
            return Err(invalid("GLB buffer view out of range"));
        }
    }
    let accessors = array(&document["accessors"], "GLB accessors")?;
    for accessor in accessors {
        if accessor["componentType"] != 5126
            || accessor["type"] != "VEC3"
            || accessor.get("normalized").is_some()
        {
            return Err(invalid("Unsupported GLB accessor"));
        }
        let count = number(&accessor["count"], "GLB accessor count")?;
        let view = views
            .get(number(&accessor["bufferView"], "GLB accessor view")?)
            .ok_or_else(|| invalid("GLB accessor references absent view"))?;
        let start = optional_offset(accessor, "byteOffset")?;
        let length = count
            .checked_mul(12)
            .ok_or_else(|| invalid("GLB accessor range overflow"))?;
        if count == 0
            || start % 4 != 0
            || start
                .checked_add(length)
                .is_none_or(|end| end > number(&view["byteLength"], "GLB view length").unwrap_or(0))
        {
            return Err(invalid("GLB accessor out of range"));
        }
        let bin_start = optional_offset(view, "byteOffset")? + start;
        for component in bin[bin_start..bin_start + length].chunks_exact(4) {
            if !f32::from_le_bytes(
                component
                    .try_into()
                    .map_err(|_| invalid("Invalid GLB float"))?,
            )
            .is_finite()
            {
                return Err(invalid("GLB contains non-finite vertex data"));
            }
        }
    }
    let nodes = array(&document["nodes"], "GLB nodes")?;
    let meshes = array(&document["meshes"], "GLB meshes")?;
    if nodes.len() != entries.len() || meshes.len() != entries.len() {
        return Err(mismatch(
            "GLB nodes/meshes must match indexed faces and edges",
        ));
    }
    let materials = array(&document["materials"], "GLB materials")?;
    let mut used_meshes = BTreeSet::new();
    let mut used_accessors = BTreeSet::new();
    let mut face_nodes = BTreeSet::new();
    for entry in entries {
        let node = nodes
            .get(entry.node)
            .ok_or_else(|| invalid("Index references absent GLB node"))?;
        for field in [
            "children",
            "matrix",
            "translation",
            "rotation",
            "scale",
            "skin",
            "weights",
            "camera",
        ] {
            if node.get(field).is_some() {
                return Err(invalid("Unsupported transformed or hierarchical GLB node"));
            }
        }
        same(
            &node["extras"]["cad_reference"],
            &entry.reference,
            "GLB node reference",
        )?;
        if node["name"] != entry.element_id {
            return Err(mismatch("GLB node name mismatch"));
        }
        let mesh_id = number(&node["mesh"], "GLB mesh index")?;
        if !used_meshes.insert(mesh_id) {
            return Err(invalid("GLB geometry entries must have distinct meshes"));
        }
        let mesh = meshes
            .get(mesh_id)
            .ok_or_else(|| invalid("GLB node references absent mesh"))?;
        if mesh["name"] != entry.element_id || mesh.get("weights").is_some() {
            return Err(mismatch("GLB mesh identity/layout mismatch"));
        }
        let primitives = array(&mesh["primitives"], "GLB primitives")?;
        if primitives.len() != 1 {
            return Err(invalid("Expected one GLB primitive per CAD element"));
        }
        let primitive = &primitives[0];
        let material_id = number(&primitive["material"], "GLB primitive material")?;
        if material_id >= materials.len() {
            return Err(invalid("GLB primitive references absent material"));
        }
        if primitive.get("indices").is_some() || primitive.get("targets").is_some() {
            return Err(invalid("Indexed or morphed GLB primitives are unsupported"));
        }
        let is_face = entry.kind == "face";
        if primitive["mode"] != if is_face { 4 } else { 1 } {
            return Err(mismatch("GLB primitive mode differs from CAD element kind"));
        }
        same(
            &primitive["extras"]["cad_reference"],
            &entry.reference,
            "GLB primitive reference",
        )?;
        let attributes = object(&primitive["attributes"], "GLB attributes")?;
        let wanted = if is_face {
            BTreeSet::from(["NORMAL", "POSITION"])
        } else {
            BTreeSet::from(["POSITION"])
        };
        if attributes
            .keys()
            .map(String::as_str)
            .collect::<BTreeSet<_>>()
            != wanted
        {
            return Err(invalid("Unsupported GLB primitive attributes"));
        }
        let expected_count = entry
            .count
            .checked_mul(if is_face { 3 } else { 2 })
            .ok_or_else(|| invalid("GLB element count overflow"))?;
        for accessor_id in attributes.values() {
            let accessor_id = number(accessor_id, "GLB attribute accessor")?;
            if !used_accessors.insert(accessor_id) {
                return Err(invalid("CAD GLB attributes must use distinct accessors"));
            }
            let accessor = accessors
                .get(accessor_id)
                .ok_or_else(|| invalid("GLB attribute references absent accessor"))?;
            if number(&accessor["count"], "GLB accessor count")? != expected_count {
                return Err(mismatch("GLB vertex count differs from geometry index"));
            }
        }
        if is_face {
            face_nodes.insert(entry.node);
        }
    }
    if used_accessors.len() != accessors.len() {
        return Err(invalid("GLB contains unbound accessors"));
    }
    let scenes = array(&document["scenes"], "GLB scenes")?;
    if document["scene"] != 0 || scenes.len() != 2 {
        return Err(invalid("Unsupported GLB scene layout"));
    }
    let all_nodes: BTreeSet<usize> = (0..nodes.len()).collect();
    for (scene, expected) in [(&scenes[0], &face_nodes), (&scenes[1], &all_nodes)] {
        let references = array(&scene["nodes"], "GLB scene nodes")?;
        let scene_nodes = references
            .iter()
            .map(|v| number(v, "GLB scene node"))
            .collect::<Result<BTreeSet<_>>>()?;
        if scene_nodes.len() != references.len() || &scene_nodes != expected {
            return Err(mismatch("GLB scenes differ from indexed geometry"));
        }
    }
    Ok(())
}
fn optional_offset(value: &Value, field: &str) -> Result<usize> {
    match value.get(field) {
        Some(v) => number(v, field),
        None => Ok(0),
    }
}

#[test]
fn staged_step_admits_only_the_exact_public_bytes() {
    let mut bytes = include_bytes!("../artifacts/cad-sample/a-countersink/model.step").to_vec();
    assert!(StagedStep::public_sample(&bytes).is_ok());
    bytes[0] ^= 1;
    assert!(StagedStep::public_sample(&bytes).is_err());
    assert!(StagedStep::public_sample(&[]).is_err());
    assert!(StagedStep::public_sample(&vec![0; StagedStep::MAX_BYTES + 1]).is_err());
}
