use crate::{
    contract::{CadReviewInput, EntityKind},
    snapshot::{Artifact, ValidatedSnapshot, hash, safe_name},
    store::{CadSnapshot, Error, Result, Store},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::{
    collections::BTreeSet,
    ffi::OsString,
    fs::{self, File},
    io::Read,
    path::{Path, PathBuf},
    process::Stdio,
    sync::Arc,
    time::Duration,
};
use tempfile::TempDir;
use tokio::{process::Command, sync::Semaphore, time::timeout};

mod project;
mod warm_section;

const DEADLINE: Duration = Duration::from_secs(30);
const OUTPUT_LIMIT: usize = 4 * 1024 * 1024;

pub(crate) struct CadWorker {
    python: PathBuf,
    slots: Semaphore,
    section: warm_section::Lane,
}

impl CadWorker {
    pub fn new(python: PathBuf) -> Self {
        Self {
            python,
            slots: Semaphore::new(2),
            section: warm_section::Lane::default(),
        }
    }

    fn local_slot(&self) -> Result<tokio::sync::SemaphorePermit<'_>> {
        self.slots
            .try_acquire()
            .map_err(|_| Error::new(503, "cad_busy", "CAD query workers are busy"))
    }

    pub async fn query(
        &self,
        store: Arc<Store>,
        preview_id: String,
        input: CadReviewInput,
    ) -> Result<Value> {
        let _slot = self.local_slot()?;
        let job = tokio::task::spawn_blocking(move || Job::prepare(&store, preview_id, input))
            .await
            .map_err(|error| Error::internal(error.to_string()))??;
        if matches!(job.input, CadReviewInput::Section { .. }) {
            return self.section.run(job, &self.python).await;
        }
        job.once(&self.python).await
    }
}

impl Job {
    async fn once(self, python: &Path) -> Result<Value> {
        let scratch = self.scratch.path();
        let mut process = Command::new(python)
            .args(["-E", "-s", "-B", "-m", "cad_samples.review"])
            .args(&self.args)
            .stdin(Stdio::null())
            .stdout(File::create(scratch.join("stdout.json"))?)
            .stderr(File::create(scratch.join("stderr.log"))?)
            .kill_on_drop(true)
            .spawn()
            .map_err(launch_error)?;
        let status = match timeout(DEADLINE, process.wait()).await {
            Ok(status) => status?,
            Err(_) => {
                let _ = process.kill().await;
                return Err(query_timeout());
            }
        };
        self.complete(status.success()).await
    }
}

fn launch_error(error: std::io::Error) -> Error {
    eprintln!("CAD worker launch failed: {error}");
    Error::new(503, "cad_unavailable", "Could not start the CAD worker")
}

fn query_timeout() -> Error {
    Error::new(504, "cad_timeout", "CAD query exceeded its deadline")
}

struct Job {
    scratch: TempDir,
    preview_id: String,
    identity: Value,
    input: CadReviewInput,
    args: Vec<OsString>,
    native_references: Vec<Value>,
    comparison: Option<Value>,
}

fn push_vector(args: &mut Vec<OsString>, name: &str, vector: &[f64; 3]) {
    args.push(name.into());
    args.extend(vector.iter().map(|value| OsString::from(value.to_string())));
}

fn section_args(
    args: &mut Vec<OsString>,
    scratch: &Path,
    section_id: &str,
    revision: u64,
    origin_mm: &[f64; 3],
    normal: &[f64; 3],
) -> Result<()> {
    if section_id.trim().is_empty()
        || section_id.len() > 128
        || section_id.contains('\0')
        || revision > 9_007_199_254_740_991
    {
        return Err(Error::invalid(
            "Section needs a nonblank ID up to 128 bytes and a safe integer revision",
        ));
    }
    if normal.iter().all(|value| *value == 0.0) {
        return Err(Error::invalid("Section normal must be nonzero"));
    }
    args.extend([
        format!("--section-id={section_id}").into(),
        "--revision".into(),
        revision.to_string().into(),
        "--output".into(),
        scratch.join("result").into_os_string(),
    ]);
    push_vector(args, "--origin", origin_mm);
    push_vector(args, "--normal", normal);
    Ok(())
}

fn archived_file<'a>(files: &'a [(String, Vec<u8>)], name: &str) -> Result<&'a [u8]> {
    files
        .iter()
        .find(|(path, _)| path == name)
        .map(|(_, bytes)| bytes.as_slice())
        .ok_or_else(|| Error::invalid("Comparison references an unavailable archived artifact"))
}

fn comparison_binding(
    store: &Store,
    preview_id: &str,
    identity: &Value,
    files: &[(String, Vec<u8>)],
    comparison_id: &str,
    part_id: &str,
    side: &str,
) -> Result<Value> {
    if comparison_id.trim().is_empty()
        || comparison_id.len() > 256
        || comparison_id.contains('\0')
        || part_id.trim().is_empty()
        || part_id.len() > 100
        || part_id.contains('\0')
        || !matches!(side, "removed" | "added")
    {
        return Err(Error::invalid(
            "Comparison section needs valid comparison and part IDs and side removed or added",
        ));
    }
    if comparison_id.starts_with("legacy-diff:") {
        let candidate = store.preview(preview_id)?;
        if candidate["cad_identity"] != *identity {
            return Err(Error::invalid(
                "Legacy comparison candidate binding mismatch",
            ));
        }
        let base_id = candidate["base_preview_id"].as_str().ok_or_else(|| {
            Error::invalid("Comparison section requires a candidate with a base preview")
        })?;
        let base = store.preview(base_id)?;
        let base_archive = store.cad_snapshot(base_id)?;
        return legacy_comparison_binding(
            &candidate,
            &base,
            files,
            &base_archive.files,
            comparison_id,
            part_id,
            side,
        );
    }
    let candidate = store.preview(preview_id)?;
    let base_id = candidate["base_preview_id"].as_str().ok_or_else(|| {
        Error::invalid("Comparison section requires a candidate with a base preview")
    })?;
    let base = store.preview(base_id)?;
    part_comparison_binding(
        &candidate,
        &base,
        identity,
        files,
        comparison_id,
        part_id,
        side,
    )
}

fn part_comparison_binding(
    candidate: &Value,
    base: &Value,
    identity: &Value,
    files: &[(String, Vec<u8>)],
    comparison_id: &str,
    part_id: &str,
    side: &str,
) -> Result<Value> {
    let bytes = archived_file(files, "comparison/parts.json")?;
    let report: Value = serde_json::from_slice(bytes)
        .map_err(|_| Error::invalid("Archived part comparison is not valid JSON"))?;
    if report["schema"] != "cad-part-comparison/v1"
        || report["comparison_id"] != comparison_id
        || report["after"] != *identity
        || base["cad_identity"].is_null()
        || report["before"] != base["cad_identity"]
    {
        return Err(Error::invalid(
            "Archived part comparison does not match this candidate and its frozen base",
        ));
    }
    let contains_part = |preview: &Value| {
        preview["geometry_refs"].as_array().is_some_and(|refs| {
            refs.iter()
                .any(|reference| reference["kind"] == "part" && reference["entity_id"] == part_id)
        })
    };
    if !contains_part(candidate) || !contains_part(base) {
        return Err(Error::invalid(
            "Compared part must exist in both frozen previews",
        ));
    }
    let parts = report["parts"]
        .as_array()
        .ok_or_else(|| Error::invalid("Archived part comparison has no part inventory"))?;
    let mut ids = BTreeSet::new();
    for part in parts {
        let id = part["part_id"]
            .as_str()
            .filter(|id| !id.trim().is_empty())
            .ok_or_else(|| Error::invalid("Archived comparison has an invalid part ID"))?;
        if !ids.insert(id) {
            return Err(Error::invalid("Archived comparison has duplicate part IDs"));
        }
    }
    let part = parts
        .iter()
        .find(|part| part["part_id"] == part_id)
        .filter(|part| part["pairing_status"] == "paired")
        .ok_or_else(|| Error::invalid("Comparison section requires an explicitly paired part"))?;
    let region = &part["regions"][side];
    let mut region_sha256 = None;
    for format in ["brep", "glb"] {
        let name = region[format]
            .as_str()
            .ok_or_else(|| Error::invalid("Selected comparison side has no archived region"))?;
        safe_name(name)?;
        let data = archived_file(files, &format!("comparison/{name}"))?;
        let digest = hash(data);
        let declared = &report["artifacts"][name];
        if declared["sha256"] != digest || declared["bytes"].as_u64() != Some(data.len() as u64) {
            return Err(Error::invalid(
                "Comparison region digest does not match its frozen artifact",
            ));
        }
        if format == "brep" {
            region_sha256 = Some(digest);
        }
    }
    Ok(json!({
        "comparison_id": comparison_id, "part_id": part_id, "side": side,
        "report_sha256": hash(bytes), "region_sha256": region_sha256,
        "before": report["before"], "after": report["after"],
    }))
}

// Unlike cad_snapshot(), this verifies the bytes again on read, against both the
// persisted binding and manifest. Source files are not part of a CAD query archive.
fn verified_root_archive(
    preview: &Value,
    files: &[(String, Vec<u8>)],
) -> Result<(Value, Vec<Artifact>)> {
    let invalid = || Error::invalid("Legacy comparison requires a bound single-root CAD archive");
    let identity = &preview["cad_identity"];
    let fields = [
        "preview_id",
        "model_uid",
        "part_id",
        "version",
        "geometry_sha256",
    ];
    if identity.as_object().is_none_or(|object| {
        object.keys().map(String::as_str).collect::<BTreeSet<_>>() != BTreeSet::from(fields)
    }) || fields
        .iter()
        .any(|field| identity[field].as_str().is_none_or(str::is_empty))
    {
        return Err(invalid());
    }
    let manifest_bytes = archived_file(files, "manifest.json")?;
    if preview["snapshot"]["manifest_sha256"] != hash(manifest_bytes) {
        return Err(Error::invalid(
            "Legacy comparison manifest binding mismatch",
        ));
    }
    let manifest: Value = serde_json::from_slice(manifest_bytes).map_err(|_| invalid())?;
    if manifest["schema"] != "cad-sample-snapshot/v1"
        || manifest["identity"] != *identity
        || manifest["units"]["CAD"] != "mm"
        || manifest["units"]["GLB"] != "m"
        || manifest["units"]["STL"] != "mm"
    {
        return Err(invalid());
    }
    let inventory = manifest["artifacts"].as_object().ok_or_else(invalid)?;
    let descriptors = preview["snapshot"]["artifacts"]
        .as_array()
        .ok_or_else(invalid)?;
    let mut names = BTreeSet::new();
    let mut artifacts = Vec::new();
    for (name, bytes) in files {
        safe_name(name)?;
        if !names.insert(name.as_str())
            || bytes.is_empty()
            || name.starts_with("source/")
            || name.starts_with("comparison/")
        {
            return Err(invalid());
        }
        let digest = hash(bytes);
        let matching: Vec<_> = descriptors
            .iter()
            .filter(|entry| entry["name"] == *name)
            .collect();
        let declared = inventory.get(name).unwrap_or(&Value::Null);
        if matching.len() != 1
            || matching[0]["sha256"] != digest
            || matching[0]["byte_length"].as_u64() != Some(bytes.len() as u64)
            || (name != "manifest.json"
                && (declared["sha256"] != digest
                    || declared["bytes"].as_u64() != Some(bytes.len() as u64)))
        {
            return Err(Error::invalid(
                "Legacy comparison archive digest or length mismatch",
            ));
        }
        artifacts.push(Artifact {
            name: name.clone(),
            bytes: bytes.clone(),
            sha256: digest,
            media_type: "application/octet-stream",
        });
    }
    let expected: BTreeSet<_> = inventory
        .keys()
        .map(String::as_str)
        .chain(["manifest.json"])
        .collect();
    if names != expected || inventory.contains_key("manifest.json") {
        return Err(invalid());
    }
    for required in [
        "model.brep",
        "model.stl",
        "model.glb",
        "geometry-index.json",
    ] {
        archived_file(files, required)?;
    }
    if hash(archived_file(files, "model.brep")?) != identity["geometry_sha256"] {
        return Err(Error::invalid(
            "Legacy comparison root BREP identity mismatch",
        ));
    }
    let index: Value = serde_json::from_slice(archived_file(files, "geometry-index.json")?)
        .map_err(|_| invalid())?;
    if index["schema"] != "cad-geometry-index/v1"
        || index["units"] != "mm"
        || index["identity"] != *identity
        || index.get("parts").is_some()
    {
        return Err(invalid());
    }
    let parts: Vec<_> = preview["geometry_refs"]
        .as_array()
        .ok_or_else(invalid)?
        .iter()
        .filter(|entry| entry["kind"] == "part")
        .collect();
    if parts.len() != 1 || parts[0]["entity_id"] != identity["part_id"] {
        return Err(invalid());
    }
    Ok((manifest, artifacts))
}

fn legacy_comparison_binding(
    candidate: &Value,
    base: &Value,
    files: &[(String, Vec<u8>)],
    base_files: &[(String, Vec<u8>)],
    comparison_id: &str,
    part_id: &str,
    side: &str,
) -> Result<Value> {
    if candidate["session_id"].as_str().is_none_or(str::is_empty)
        || candidate["session_id"] != base["session_id"]
        || candidate["base_preview_id"] != base["id"]
        || base["id"].as_str().is_none_or(str::is_empty)
        || !matches!(side, "removed" | "added")
    {
        return Err(Error::invalid(
            "Legacy comparison must use this candidate's same-session frozen base",
        ));
    }
    let (manifest, artifacts) = verified_root_archive(candidate, files)?;
    verified_root_archive(base, base_files)?;
    if candidate["cad_identity"]["part_id"] != part_id || base["cad_identity"]["part_id"] != part_id
    {
        return Err(Error::invalid(
            "Legacy comparison must select the root part in both previews",
        ));
    }
    let bytes = archived_file(files, "diff/diff.json")?;
    let digest = hash(bytes);
    if comparison_id != format!("legacy-diff:{digest}:solid-difference-1") {
        return Err(Error::invalid(
            "Legacy comparison ID does not match the archived report",
        ));
    }
    let report = crate::parameter_diff::validate_legacy_archive(
        &manifest,
        &candidate["cad_identity"],
        &artifacts,
        &base["cad_identity"],
    )
    .map_err(|error| Error::invalid(error.message))?;
    let change = report["changes"]
        .as_array()
        .filter(|changes| changes.len() == 1)
        .and_then(|changes| changes.first())
        .ok_or_else(|| {
            Error::invalid("Legacy comparison requires one supported changed root part")
        })?;
    let region = &change["regions"][side];
    if region.is_null() {
        return Err(Error::invalid(
            "Selected legacy comparison side has no archived region",
        ));
    }
    let region_sha256 = hash(archived_file(files, &format!("diff/{side}/model.brep"))?);
    Ok(json!({
        "comparison_id": comparison_id, "part_id": part_id, "side": side,
        "report_sha256": digest, "region_sha256": region_sha256,
        "before": report["before"], "after": report["after"],
    }))
}

impl Job {
    fn prepare(store: &Store, preview_id: String, input: CadReviewInput) -> Result<Self> {
        let archive = store.cad_snapshot(&preview_id)?;
        Self::prepare_snapshot(store, preview_id, input, archive)
    }

    // The only pre-archive operation is intersection of two named solids.
    // Pin this private job to the validated manifest, never a preview in SQLite.
    fn for_candidate(store: &Store, draft: &ValidatedSnapshot, parts: [String; 2]) -> Result<Self> {
        if parts.iter().any(|name| {
            !draft
                .geometry_refs
                .iter()
                .any(|r| r.kind == EntityKind::Part && &r.entity_id == name)
        }) {
            return Err(Error::reference("Unknown candidate part"));
        }
        let manifest = draft
            .artifacts
            .iter()
            .find(|a| a.name == "manifest.json")
            .ok_or_else(worker_error)?;
        if hash(&manifest.bytes) != manifest.sha256 || draft.manifest["identity"] != draft.identity
        {
            return Err(worker_error());
        }
        // Like Store::cad_snapshot, stage the manifest's artifacts for local
        // verification, but never stage the separate executable source tree.
        let archive = CadSnapshot {
            identity: draft.identity.clone(),
            files: draft
                .artifacts
                .iter()
                .filter(|a| !a.name.starts_with("source/"))
                .map(|a| (a.name.clone(), a.bytes.clone()))
                .collect(),
        };
        Self::prepare_snapshot(
            store,
            manifest.sha256.clone(),
            CadReviewInput::PartInterference { parts },
            archive,
        )
    }

    fn prepare_snapshot(
        store: &Store,
        preview_id: String,
        input: CadReviewInput,
        archive: CadSnapshot,
    ) -> Result<Self> {
        use CadReviewInput::*;
        let scratch = tempfile::Builder::new().prefix("marker-cad-").tempdir()?;
        let mut args = Vec::new();
        let mut native_references = Vec::new();
        let mut comparison = None;
        match &input {
            Section {
                section_id,
                revision,
                origin_mm,
                normal,
            } => {
                args.push("section".into());
                section_args(
                    &mut args,
                    scratch.path(),
                    section_id,
                    *revision,
                    origin_mm,
                    normal,
                )?;
            }
            ComparisonSection {
                comparison_id,
                part_id,
                side,
                section_id,
                revision,
                origin_mm,
                normal,
            } => {
                comparison = Some(comparison_binding(
                    store,
                    &preview_id,
                    &archive.identity,
                    &archive.files,
                    comparison_id,
                    part_id,
                    side,
                )?);
                args.extend([
                    "comparison-section".into(),
                    format!("--comparison-id={comparison_id}").into(),
                    format!("--part-id={part_id}").into(),
                    format!("--side={side}").into(),
                ]);
                section_args(
                    &mut args,
                    scratch.path(),
                    section_id,
                    *revision,
                    origin_mm,
                    normal,
                )?;
            }
            PickDirection {
                reference,
                point_mm,
                max_distance_mm,
            } => {
                if *max_distance_mm <= 0.0 {
                    return Err(Error::invalid("Max pick distance must be positive"));
                }
                let native =
                    store.resolve_reference(&preview_id, reference.clone())?["cad_reference"]
                        .clone();
                let path = scratch.path().join("pick.json");
                fs::write(&path, serde_json::to_vec(&native)?)?;
                args.extend([
                    "pick-direction".into(),
                    "--reference".into(),
                    path.into_os_string(),
                    "--max-distance-mm".into(),
                    max_distance_mm.to_string().into(),
                ]);
                push_vector(&mut args, "--point", point_mm);
                native_references.push(native);
            }
            EdgeLoops { edge, face } => {
                if edge.is_none() && face.is_none() {
                    return Err(Error::invalid(
                        "Supply an edge reference, a face reference, or both",
                    ));
                }
                args.push("edge-loops".into());
                for (reference, kind, flag, filename) in [
                    (edge, EntityKind::Edge, "--edge", "edge.json"),
                    (face, EntityKind::Face, "--face", "face.json"),
                ] {
                    if let Some(reference) = reference {
                        if reference.kind != kind {
                            return Err(Error::reference(
                                "Unexpected kind for CAD query reference",
                            ));
                        }
                        let resolved = store.resolve_reference(&preview_id, reference.clone())?;
                        let path = scratch.path().join(filename);
                        fs::write(&path, serde_json::to_vec(&resolved["cad_reference"])?)?;
                        args.extend([flag.into(), path.into_os_string()]);
                    }
                }
            }
            MeasureDistance { points } => {
                let mut picks = Vec::with_capacity(2);
                for pick in points {
                    if pick.max_distance_mm <= 0.0 {
                        return Err(Error::invalid("Max pick distance must be positive"));
                    }
                    let native =
                        store.resolve_reference(&preview_id, pick.reference.clone())?["cad_reference"]
                            .clone();
                    picks.push(json!({"reference": native, "point_mm": pick.point_mm,
                                      "max_distance_mm": pick.max_distance_mm}));
                    native_references.push(native);
                }
                let path = scratch.path().join("points.json");
                fs::write(&path, serde_json::to_vec(&picks)?)?;
                args.extend([
                    "measure-distance".into(),
                    "--points".into(),
                    path.into_os_string(),
                ]);
            }
            MeasureGap { references } => {
                for reference in references {
                    let resolved = store.resolve_reference(&preview_id, reference.clone())?;
                    native_references.push(resolved["cad_reference"].clone());
                }
                if native_references[0] == native_references[1] {
                    return Err(Error::reference("Select two different CAD faces or edges"));
                }
                let path = scratch.path().join("references.json");
                fs::write(&path, serde_json::to_vec(&native_references)?)?;
                args.extend([
                    "measure-gap".into(),
                    "--references".into(),
                    path.into_os_string(),
                ]);
            }
            PartInterference { parts } => {
                if !matches!(
                    archive.identity["version"].as_str(),
                    Some(crate::source_project::NATIVE_VERSION | "fcstd-frozen-v1")
                ) || parts[0] == parts[1]
                {
                    return Err(Error::reference("Two different FreeCAD parts are required"));
                }
                args.extend([
                    "interference".into(),
                    format!("--left={}", parts[0]).into(),
                    format!("--right={}", parts[1]).into(),
                ]);
            }
            MeasureCircle { edge } => {
                if edge.kind != EntityKind::Edge {
                    return Err(Error::reference("Circle measurements require a CAD edge"));
                }
                let native =
                    store.resolve_reference(&preview_id, edge.clone())?["cad_reference"].clone();
                let path = scratch.path().join("edge.json");
                fs::write(&path, serde_json::to_vec(&native)?)?;
                args.extend([
                    "measure-circle".into(),
                    "--edge".into(),
                    path.into_os_string(),
                ]);
                native_references.push(native);
            }
        }
        let snapshot = scratch.path().join("snapshot");
        for (name, content) in archive.files {
            safe_name(&name)?;
            let path = snapshot.join(name);
            fs::create_dir_all(path.parent().expect("snapshot relative path has a parent"))?;
            fs::write(path, content)?;
        }
        args.extend(["--snapshot".into(), snapshot.into_os_string()]);
        Ok(Self {
            scratch,
            preview_id,
            identity: archive.identity,
            input,
            args,
            native_references,
            comparison,
        })
    }

    async fn complete(self, success: bool) -> Result<Value> {
        tokio::task::spawn_blocking(move || self.finish(success))
            .await
            .map_err(|error| Error::internal(error.to_string()))?
    }

    fn finish(self, success: bool) -> Result<Value> {
        let scratch = self.scratch.path();
        if !success {
            if let Ok(bytes) = read_limited(&scratch.join("stderr.log")) {
                let diagnostic = String::from_utf8_lossy(&bytes);
                if matches!(
                    self.input,
                    CadReviewInput::PickDirection { .. } | CadReviewInput::MeasureDistance { .. }
                ) && diagnostic.lines().last().is_some_and(|line| {
                    serde_json::from_str::<Value>(line)
                        .is_ok_and(|failure| failure["code"] == "pick_unresolved")
                }) {
                    return Err(Error::new(
                        422,
                        "pick_unresolved",
                        if matches!(self.input, CadReviewInput::PickDirection { .. }) {
                            "No unique CAD interior point within the requested pick distance"
                        } else {
                            "No unique CAD point within the requested pick distance"
                        },
                    ));
                }
                eprintln!(
                    "CAD worker failed: {}",
                    diagnostic.chars().take(1024).collect::<String>()
                );
            }
            return Err(worker_error());
        }
        let mut result: Value =
            serde_json::from_slice(&read_limited(&scratch.join("stdout.json"))?)
                .map_err(|_| worker_error())?;
        let status = result["status"].as_str().unwrap_or_default();
        match &self.input {
            CadReviewInput::Section {
                section_id,
                revision,
                ..
            }
            | CadReviewInput::ComparisonSection {
                section_id,
                revision,
                ..
            } => {
                if result["schema"] != "cad-plane-section/v1"
                    || result["identity"] != self.identity
                    || result["section_id"] != *section_id
                    || result["revision"] != *revision
                    || !matches!(status, "intersected" | "coincident" | "empty" | "contact")
                    || self
                        .comparison
                        .as_ref()
                        .is_some_and(|binding| result.get("comparison") != Some(binding))
                {
                    return Err(worker_error());
                }
                if !result["brep"].is_null() {
                    let data = read_limited(&scratch.join("result").join("section.brep"))?;
                    let digest = hash(&data);
                    if result["brep"]["sha256"] != digest {
                        return Err(worker_error());
                    }
                    result["brep"] = json!({
                        "sha256": digest,
                        "byte_length": data.len(),
                        "data_base64": STANDARD.encode(data),
                    });
                }
            }
            CadReviewInput::PickDirection { .. } => {
                if result["schema"] != "cad-pick-direction/v1"
                    || status != "resolved"
                    || Some(&result["reference"]) != self.native_references.first()
                {
                    return Err(worker_error());
                }
            }
            CadReviewInput::EdgeLoops { .. } => {
                if result["schema"] != "cad-edge-loops/v1"
                    || result["identity"] != self.identity
                    || !matches!(status, "listed" | "resolved" | "ambiguous" | "not_found")
                {
                    return Err(worker_error());
                }
            }
            CadReviewInput::MeasureDistance { .. } => {
                let points = result["points"].as_array().ok_or_else(worker_error)?;
                if result["schema"] != "cad-distance-measurement/v1"
                    || result["identity"] != self.identity
                    || result["units"] != "mm"
                    || status != "measured"
                    || points.len() != self.native_references.len()
                    || !points
                        .iter()
                        .zip(&self.native_references)
                        .all(|(anchor, reference)| {
                            &anchor["reference"] == reference
                                && is_point(&anchor["point_mm"])
                                && is_point(&anchor["pick_mm"])
                                && anchor["snap_distance_mm"]
                                    .as_f64()
                                    .is_some_and(|mm| mm >= 0.0)
                        })
                    || !result["distance_mm"].as_f64().is_some_and(|mm| mm >= 0.0)
                {
                    return Err(worker_error());
                }
            }
            CadReviewInput::MeasureGap { .. } => {
                let [a, b]: [[f64; 3]; 2] = serde_json::from_value(result["points_mm"].clone())
                    .map_err(|_| worker_error())?;
                let span = (a[0] - b[0]).hypot(a[1] - b[1]).hypot(a[2] - b[2]);
                if result["schema"] != "cad-element-gap/v1"
                    || result["identity"] != self.identity
                    || result["references"].as_array() != Some(&self.native_references)
                    || result["units"] != "mm"
                    || status != "measured"
                    || !result["distance_mm"].as_f64().is_some_and(|mm| {
                        // OCCT may return any witness pair within its confusion tolerance.
                        mm.is_finite() && mm >= 0.0 && (span - mm).abs() <= 1e-7 + mm * 1e-12
                    })
                {
                    return Err(worker_error());
                }
            }
            CadReviewInput::PartInterference { parts } => {
                let volume = result["volume_mm3"]
                    .as_f64()
                    .filter(|v| v.is_finite() && *v >= 0.0)
                    .ok_or_else(worker_error)?;
                let valid_gap = match result.get("minimum_gap_mm") {
                    Some(Value::Null) => volume == 0.0,
                    Some(value) => value.as_f64().is_some_and(|gap| {
                        gap.is_finite() && gap >= 0.0 && (volume == 0.0 || gap == 0.0)
                    }),
                    None => false,
                };
                if result["schema"] != "cad-part-interference/v1"
                    || result["identity"] != self.identity
                    || result["parts"] != json!(parts)
                    || result["units"] != "mm3"
                    || status != "measured"
                    || !valid_gap
                {
                    return Err(worker_error());
                }
            }
            CadReviewInput::MeasureCircle { .. } => {
                let dimensions_valid = match status {
                    "measured" => {
                        result["geometry_type"] == "CIRCLE"
                            && result["closed"].is_boolean()
                            && is_point(&result["centre_mm"])
                            && result["radius_mm"].as_f64().is_some_and(|mm| mm > 0.0)
                            && result["diameter_mm"].as_f64().is_some_and(|mm| mm > 0.0)
                    }
                    "unsupported" => {
                        result["geometry_type"].is_string()
                            && result["geometry_type"] != "CIRCLE"
                            && result.get("radius_mm").is_none()
                            && result.get("diameter_mm").is_none()
                    }
                    _ => false,
                };
                if result["schema"] != "cad-circle-measurement/v1"
                    || result["identity"] != self.identity
                    || result["units"] != "mm"
                    || Some(&result["reference"]) != self.native_references.first()
                    || !dimensions_valid
                {
                    return Err(worker_error());
                }
            }
        }
        Ok(json!({"preview_id": self.preview_id, "cad_identity": self.identity, "result": result}))
    }
}

fn is_point(value: &Value) -> bool {
    value.as_array().is_some_and(|coords| {
        coords.len() == 3 && coords.iter().all(|coordinate| coordinate.is_number())
    })
}

fn read_limited(path: &Path) -> Result<Vec<u8>> {
    let mut bytes = Vec::new();
    File::open(path)
        .and_then(|file| file.take(OUTPUT_LIMIT as u64 + 1).read_to_end(&mut bytes))
        .map_err(|_| worker_error())?;
    if bytes.len() > OUTPUT_LIMIT {
        return Err(worker_error());
    }
    Ok(bytes)
}

fn worker_error() -> Error {
    Error::new(
        502,
        "cad_query_failed",
        "CAD worker could not produce a valid query result",
    )
}

#[cfg(test)]
#[path = "cad_review_tests.rs"]
mod tests;
