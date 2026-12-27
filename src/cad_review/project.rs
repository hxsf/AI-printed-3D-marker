//! Exact model tools use the current project's kernel. The browser keeps its
//! own local review lane. Neither DB access nor CLI arguments cross this link.
use super::{
    CadReviewInput, CadWorker, Error, Job, OUTPUT_LIMIT, Result, Store, Value, hash, json,
    query_timeout, worker_error,
};
use crate::{
    project_runtime::{Operation, Scope},
    snapshot::ValidatedSnapshot,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use std::{fs, sync::Arc};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    time::timeout,
};

const INPUT_LIMIT: usize = 16 * 1024 * 1024;

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct NoMeasurement {
    status: String,
    request_sha256: String,
}

// A query and its plan share the project Worker. A broken connection or
// unverifiable result must stop the plan, unlike a bound solver refusal.
fn project_fault(mut error: Error) -> Error {
    if matches!(error.code, "cad_query_failed" | "cad_timeout") {
        error.code = "project_query_interrupted";
    }
    error
}

impl CadWorker {
    pub(crate) async fn model_query(
        &self,
        store: Arc<Store>,
        preview_id: String,
        input: CadReviewInput,
        scope: Option<&Scope>,
    ) -> Result<Value> {
        let Some(scope) = scope else {
            return self.query(store, preview_id, input).await;
        };
        let (job, line) = tokio::task::spawn_blocking(move || {
            let job = Job::prepare(&store, preview_id, input)?;
            let preview = store.preview(&job.preview_id)?;
            if preview["cad_identity"] != job.identity {
                return Err(worker_error());
            }
            let line = job.project_request(
                preview["snapshot"]["manifest_sha256"]
                    .as_str()
                    .ok_or_else(worker_error)?,
            )?;
            Ok::<_, Error>((job, line))
        })
        .await
        .map_err(|_| project_fault(worker_error()))?
        .map_err(project_fault)?;

        job.run_project(scope, line).await
    }

    pub(crate) async fn candidate_interference(
        &self,
        store: Arc<Store>,
        draft: Arc<ValidatedSnapshot>,
        parts: [String; 2],
        scope: Option<&Scope>,
    ) -> Result<Value> {
        let in_project = scope.is_some();
        let _slot = if in_project {
            None
        } else {
            Some(self.local_slot()?)
        };
        let (job, line) = tokio::task::spawn_blocking(move || {
            let job = Job::for_candidate(&store, &draft, parts)?;
            let line = in_project
                .then(|| job.project_request(&job.preview_id))
                .transpose()?;
            Ok::<_, Error>((job, line))
        })
        .await
        .map_err(|_| worker_error())
        .and_then(|result| result)
        .map_err(|e| if in_project { project_fault(e) } else { e })?;
        match (scope, line) {
            (Some(scope), Some(line)) => job.run_project(scope, line).await,
            (None, None) => job.once(&self.python).await,
            _ => Err(project_fault(worker_error())),
        }
    }
}

impl Job {
    async fn run_project(self, scope: &Scope, line: Vec<u8>) -> Result<Value> {
        let mut stream = scope.connect(Operation::Query).await?;
        let mut output = Vec::new();
        // The project manager gives the kernel 60s, independently of
        // startup and the desktop worker's local process deadline.
        timeout(std::time::Duration::from_secs(70), async {
            // LF terminates the request. Closing the write half cancels the job.
            stream.write_all(&line).await?;
            stream
                .take(OUTPUT_LIMIT as u64 + 1)
                .read_to_end(&mut output)
                .await
        })
        .await
        .map_err(|_| project_fault(query_timeout()))?
        .map_err(|_| project_fault(worker_error()))?;
        if output.is_empty() || output.len() > OUTPUT_LIMIT {
            return Err(project_fault(worker_error()));
        }
        if output.len() <= 160
            && let Ok(reply) = serde_json::from_slice::<NoMeasurement>(&output)
            && reply.status == "no_measurement"
            && reply.request_sha256 == hash(&line)
        {
            // measurement::unavailable turns this into ok:false. There is
            // no measurement to persist, publish, or use as geometry.
            return Err(worker_error());
        }
        let path = self.scratch.path().join("stdout.json");
        tokio::task::spawn_blocking(move || fs::write(path, output))
            .await
            .map_err(|_| project_fault(worker_error()))??;
        self.complete(true).await.map_err(project_fault)
    }

    fn project_request(&self, manifest_sha256: &str) -> Result<Vec<u8>> {
        let root = self.scratch.path().join("snapshot");
        let manifest_bytes = fs::read(root.join("manifest.json"))?;
        if hash(&manifest_bytes) != manifest_sha256 {
            return Err(worker_error());
        }
        let manifest: Value = serde_json::from_slice(&manifest_bytes)?;
        let index_bytes = fs::read(root.join("geometry-index.json"))?;
        let brep = fs::read(root.join("model.brep"))?;
        let artifacts = &manifest["artifacts"];
        if manifest["schema"] != "cad-sample-snapshot/v1"
            || manifest["identity"] != self.identity
            || artifacts["geometry-index.json"]["sha256"] != hash(&index_bytes)
            || artifacts["model.brep"]["sha256"] != self.identity["geometry_sha256"]
            || self.identity["geometry_sha256"] != hash(&brep)
        {
            return Err(worker_error());
        }
        let too_large = || {
            Error::new(
                413,
                "cad_query_too_large",
                "Project CAD query exceeds its input limit",
            )
        };
        if brep.len() > INPUT_LIMIT * 3 / 4 {
            return Err(too_large());
        }
        let mut index: Value = serde_json::from_slice(&index_bytes)?;
        if index["identity"] != self.identity
            || index["schema"] != "cad-geometry-index/v1"
            || index["units"] != "mm"
        {
            return Err(worker_error());
        }
        // Preserve topology order and ownership for every face and edge, but
        // only the selected elements need their descriptions and full refs.
        for key in ["faces", "edges"] {
            for entry in index[key].as_array_mut().ok_or_else(worker_error)? {
                let reference = &entry["reference"];
                *entry = if self.native_references.contains(reference) {
                    json!({"element_id":entry["element_id"],"ordinal":entry["ordinal"],
                           "description":entry["description"],"reference":reference})
                } else {
                    json!({"element_id":entry["element_id"],"reference":{"part_id":reference["part_id"]}})
                };
            }
        }
        let mut inventory = json!({"identity":self.identity});
        let query = match &self.input {
            CadReviewInput::MeasureGap { .. } => {
                json!({"operation":"measure_gap","references":self.native_references})
            }
            CadReviewInput::PartInterference { parts } => {
                if self.identity["version"] == "fcstd-frozen-v1" {
                    inventory["source"] = json!({"kind":manifest["source"]["kind"]});
                    // Only the inventory keys are relevant, not user-supplied labels.
                    let mut labels = manifest["parameters"]["part_labels"].clone();
                    for label in labels
                        .as_object_mut()
                        .ok_or_else(worker_error)?
                        .values_mut()
                    {
                        *label = Value::Null;
                    }
                    inventory["parameters"] = json!({"part_labels": labels});
                } else {
                    let parts = manifest["native"]["parts"]
                        .as_array()
                        .ok_or_else(worker_error)?;
                    let tips: Vec<_> = parts
                        .iter()
                        .map(|part| json!({"tip":part["tip"]}))
                        .collect();
                    inventory["native"] = json!({"parts":tips});
                }
                json!({"operation":"check_interference","parts":parts})
            }
            _ => return Err(worker_error()),
        };
        index
            .as_object_mut()
            .ok_or_else(worker_error)?
            .retain(|key, _| matches!(key.as_str(), "units" | "faces" | "edges" | "parts"));
        let mut line = serde_json::to_vec(&json!({
            "manifest":inventory, "index":index, "brep":STANDARD.encode(brep), "query":query
        }))?;
        line.push(b'\n');
        if line.len() > INPUT_LIMIT {
            return Err(too_large());
        }
        Ok(line)
    }
}
