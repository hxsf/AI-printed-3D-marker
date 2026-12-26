//! Browser-facing capability snapshot. This is not a readiness promise: it
//! reads the services installed on this router, never a project's workload.
use super::{AgentSupervisor, CadWorker, Slicer};
use crate::provider::Provider;
use axum::{Extension, Json, http::HeaderMap};
use serde_json::{Value, json};
use std::sync::Arc;

/// Installed with the STEP routes only, including in the project stack.
#[derive(Clone, Copy)]
pub(super) struct StepQueue;

pub(super) async fn read(
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    Extension(cad): Extension<Option<Arc<CadWorker>>>,
    Extension(slicer): Extension<Option<Arc<Slicer>>>,
    queue: Option<Extension<StepQueue>>,
    provider: Option<Extension<Provider>>,
    headers: HeaderMap,
) -> Json<Value> {
    let project = supervisor
        .as_deref()
        .and_then(AgentSupervisor::project_runtime);
    let mode = if project.is_some() {
        "projects"
    } else if supervisor.is_some() {
        "managed"
    } else if queue.is_some() {
        "queue"
    } else if cad.is_some() && slicer.is_none() {
        "review"
    } else {
        "api"
    };
    let manager = match project {
        None => "not_applicable",
        Some(runtime) => match runtime.manager_reachable().await {
            Some(true) => "reachable",
            Some(false) => "unreachable",
            None => "unknown",
        },
    };
    let model = provider.map_or("disabled", |p| p.runtime_status(&headers));
    let slicing = slicer
        .as_deref()
        .map_or("disabled", Slicer::configured_mode);
    Json(json!({
        "mode":mode, "manager":manager, "model":model, "slicing":slicing,
        "cad_review":cad.is_some(), "step_import":queue.is_some(),
        "model_connection":"unknown", "slice_readiness":"unknown"
    }))
}
