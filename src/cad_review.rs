use crate::{
    contract::{CadReviewInput, EntityKind},
    snapshot::{hash, safe_name},
    store::{Error, Result, Store},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::{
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

const DEADLINE: Duration = Duration::from_secs(30);
const OUTPUT_LIMIT: usize = 4 * 1024 * 1024;

pub(crate) struct CadWorker {
    python: PathBuf,
    slots: Semaphore,
}

impl CadWorker {
    pub fn new(python: PathBuf) -> Self {
        Self {
            python,
            slots: Semaphore::new(2),
        }
    }

    pub async fn query(
        &self,
        store: Arc<Store>,
        preview_id: String,
        input: CadReviewInput,
    ) -> Result<Value> {
        let _slot = self
            .slots
            .try_acquire()
            .map_err(|_| Error::new(503, "cad_busy", "CAD query workers are busy"))?;
        let job = tokio::task::spawn_blocking(move || Job::prepare(&store, preview_id, input))
            .await
            .map_err(|error| Error::internal(error.to_string()))??;
        let scratch = job.scratch.path();
        let mut process = Command::new(&self.python)
            .args(["-E", "-s", "-B", "-m", "cad_samples.review"])
            .args(&job.args)
            .stdin(Stdio::null())
            .stdout(File::create(scratch.join("stdout.json"))?)
            .stderr(File::create(scratch.join("stderr.log"))?)
            .kill_on_drop(true)
            .spawn()
            .map_err(|error| {
                eprintln!("CAD worker launch failed: {error}");
                Error::new(503, "cad_unavailable", "Could not start the CAD worker")
            })?;
        let status = match timeout(DEADLINE, process.wait()).await {
            Ok(status) => status?,
            Err(_) => {
                let _ = process.kill().await;
                return Err(Error::new(
                    504,
                    "cad_timeout",
                    "CAD query exceeded its deadline",
                ));
            }
        };
        tokio::task::spawn_blocking(move || job.finish(status.success()))
            .await
            .map_err(|error| Error::internal(error.to_string()))?
    }
}

struct Job {
    scratch: TempDir,
    preview_id: String,
    identity: Value,
    input: CadReviewInput,
    args: Vec<OsString>,
    native_references: Vec<Value>,
}

fn push_vector(args: &mut Vec<OsString>, name: &str, vector: &[f64; 3]) {
    args.push(name.into());
    args.extend(vector.iter().map(|value| OsString::from(value.to_string())));
}

impl Job {
    fn prepare(store: &Store, preview_id: String, input: CadReviewInput) -> Result<Self> {
        use CadReviewInput::*;
        let archive = store.cad_snapshot(&preview_id)?;
        let scratch = tempfile::Builder::new().prefix("marker-cad-").tempdir()?;
        let mut args = Vec::new();
        let mut native_references = Vec::new();
        match &input {
            Section {
                section_id,
                revision,
                origin_mm,
                normal,
            } => {
                if section_id.trim().is_empty()
                    || section_id.len() > 128
                    || section_id.contains('\0')
                    || *revision > 9_007_199_254_740_991
                {
                    return Err(Error::invalid(
                        "Section needs a nonblank ID up to 128 bytes and a safe integer revision",
                    ));
                }
                if normal.iter().all(|value| *value == 0.0) {
                    return Err(Error::invalid("Section normal must be nonzero"));
                }
                args.extend([
                    "section".into(),
                    format!("--section-id={section_id}").into(),
                    "--revision".into(),
                    revision.to_string().into(),
                    "--output".into(),
                    scratch.path().join("result").into_os_string(),
                ]);
                push_vector(&mut args, "--origin", origin_mm);
                push_vector(&mut args, "--normal", normal);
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
        })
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
            } => {
                if result["schema"] != "cad-plane-section/v1"
                    || result["identity"] != self.identity
                    || result["section_id"] != *section_id
                    || result["revision"] != *revision
                    || !matches!(status, "intersected" | "coincident" | "empty" | "contact")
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
