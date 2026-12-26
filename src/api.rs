use crate::{
    agent_supervisor::{AgentSupervisor, SourceRunner},
    cad_review::CadWorker,
    contract::*,
    conversation::{self, MessageInput},
    feedback::{self, FeedbackInput},
    feedback_actions::{self, ActionInput},
    feedback_capture::{self, CaptureInput, ExportInput},
    feedback_discard::{self, DiscardInput},
    feedback_issue::{self, DraftInput},
    feedback_materials::{self, UploadInput},
    print_queue::{QueuePage, QueueSelection},
    project_dialogue::ProjectDecisionInput,
    releases::{ReleasePage, ReleaseSelection},
    remote_worker::{self, CompleteInput, RemoteMode, WorkerInput},
    slicing::{ConfirmationInput, SlicePage, SliceRequest, Slicer},
    source_edit::{BuildSource, StartSourceDialogue, StartSourceEdit},
    store::{Error, Result, Store},
    supplements::{self, SupplementInput},
};
use axum::{
    Extension, Json, Router,
    extract::{
        DefaultBodyLimit, FromRequest, Path, Query, Request, State, rejection::JsonRejection,
    },
    http::{Method, StatusCode, header},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use serde::{Deserialize, de::DeserializeOwned};
use serde_json::{Value, json};
use std::{path::PathBuf, sync::Arc};

mod event_stream;
mod model_job;
#[cfg(feature = "pcb-inspect")]
mod pcb_inspect;
#[cfg(feature = "pcb-inspect")]
pub(crate) mod pcb_trial;
mod slice_tasks;

impl IntoResponse for Error {
    fn into_response(self) -> Response {
        let mut error = json!({"code":self.code,"message":self.message});
        if let Some(sid) = self.active_session_id {
            error["active_session_id"] = json!(sid);
        }
        (
            StatusCode::from_u16(self.status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR),
            Json(json!({"error":error})),
        )
            .into_response()
    }
}

// Keep malformed JSON/type errors in the same documented envelope as domain errors.
pub struct Body<T>(pub(crate) T);
impl<S, T> FromRequest<S> for Body<T>
where
    S: Send + Sync,
    T: DeserializeOwned,
{
    type Rejection = Response;
    async fn from_request(req: Request, state: &S) -> std::result::Result<Self, Self::Rejection> {
        let result: std::result::Result<Json<T>, JsonRejection> =
            Json::from_request(req, state).await;
        result.map(|Json(body)| Self(body)).map_err(|error| {
            (
                error.status(),
                Json(json!({"error":{"code":"bad_input","message":error.body_text()}})),
            )
                .into_response()
        })
    }
}

pub fn router(store: Arc<Store>) -> Router {
    router_with_options(store, None, None)
}

pub fn router_managed(store: Arc<Store>, supervisor: Option<Arc<AgentSupervisor>>) -> Router {
    router_with_slicing(store, supervisor, None)
}

pub fn router_with_slicing(
    store: Arc<Store>,
    supervisor: Option<Arc<AgentSupervisor>>,
    slicer: Option<Arc<Slicer>>,
) -> Router {
    router_with_services(store, None, supervisor, slicer)
}

pub fn router_with_options(
    store: Arc<Store>,
    python: Option<PathBuf>,
    supervisor: Option<Arc<AgentSupervisor>>,
) -> Router {
    router_with_services(store, python, supervisor, None)
}

pub fn router_with_services(
    store: Arc<Store>,
    python: Option<PathBuf>,
    supervisor: Option<Arc<AgentSupervisor>>,
    slicer: Option<Arc<Slicer>>,
) -> Router {
    let cad = supervisor
        .as_ref()
        .and_then(|manager| manager.cad_worker())
        .or_else(|| python.map(CadWorker::new).map(Arc::new));
    // Keep the experiment out of the private attempt socket and managed agents.
    #[cfg(feature = "pcb-inspect")]
    if let Some(worker) = cad.clone().filter(|_| supervisor.is_none()) {
        return router_with_worker(store.clone(), cad, supervisor, slicer)
            .merge(pcb_inspect::routes(store, worker));
    }
    // Only the public, non-replay managed router owns settings. The
    // per-attempt Agent socket never receives a provider or its credentials.
    if supervisor.as_ref().is_some_and(|m| !m.scripted_replay())
        && std::env::var_os("MARKER_PROVIDER_ACCESS_FILE").is_some()
    {
        let mut provider = crate::provider::Provider::new(true);
        provider.managed_source = true;
        return router_with_worker(store, cad, supervisor, slicer)
            .merge(
                Router::new()
                    .route(
                        "/v1/provider",
                        post(crate::provider::settings).layer(DefaultBodyLimit::max(8192)),
                    )
                    .layer(middleware::from_fn(no_store)),
            )
            .layer(Extension(provider));
    }
    router_with_worker(store, cad, supervisor, slicer)
}

/// Keep the dedicated settings private even when the rest of the startup
/// binding is missing or malformed. Only the explicit demo uses no provider.
pub fn selected_provider_requested() -> bool {
    std::env::var_os("MARKER_SELECTED_POCKET_CREATE").is_some()
        || std::env::var_os("MARKER_SELECTED_IMPORT").is_some()
        || std::env::var_os("MARKER_SELECTED_AGENT_SESSION_ID").is_some()
        || std::env::var_os("MARKER_SELECTED_AGENT_MODE").is_some_and(|v| v != "replay-v1")
}

/// Explicit trusted-local socketless fixture mode. No managed/source/initial Agent is enabled.
pub fn router_with_remote_worker(store: Arc<Store>, python: Option<PathBuf>) -> Router {
    router_with_remote_initial(store, python, None, None)
}

pub fn router_with_remote_initial(
    store: Arc<Store>,
    python: Option<PathBuf>,
    decision: Option<PathBuf>,
    slicer: Option<Arc<Slicer>>,
) -> Router {
    let provider = crate::provider::Provider::new(decision.is_none());
    let worker_routes = Router::new()
        .route(
            "/v1/provider",
            post(crate::provider::settings).layer(DefaultBodyLimit::max(8192)),
        )
        .route(
            "/v1/sessions/{sid}/attempts/{aid}/confirm-parameter",
            post(crate::provider::proposal::confirm),
        )
        .route("/v1/worker/jobs/claim", post(claim_worker_job))
        .route("/v1/worker/jobs/{id}", get(read_worker_job))
        .route("/v1/worker/jobs/{id}/confirm", post(confirm_worker_job))
        .route("/v1/worker/jobs/{id}/complete", post(complete_worker_job))
        .layer(DefaultBodyLimit::max(1024))
        .merge(crate::step_import::routes())
        .layer(middleware::from_fn(no_store))
        .with_state(store.clone());
    #[cfg(feature = "pcb-inspect")]
    let host = python
        .as_ref()
        .and_then(|_| pcb_trial::Host::configured(store.clone(), &provider));
    // Only the ordinary single-worker service can advertise the built-in
    // recipe. A dedicated decision executable or private trial owns its mode.
    let local_initial = decision.is_none() && !provider.selected_only;
    #[cfg(feature = "pcb-inspect")]
    let local_initial = local_initial && host.is_none();
    let routes = router_with_services(store.clone(), python, None, slicer)
        .merge(worker_routes)
        .layer(Extension(provider.clone()))
        .layer(Extension(RemoteMode {
            initial_decision: decision,
            local_initial,
        }));
    #[cfg(feature = "pcb-inspect")]
    if let Some(host) = host {
        return pcb_trial::create::restrict_uploads(&host, routes)
            .merge(pcb_trial::routes(store, provider))
            .layer(Extension(Arc::new(host)));
    }
    routes
}

async fn claim_worker_job(
    State(store): State<Arc<Store>>,
    Body(input): Body<WorkerInput>,
) -> Result<Json<Value>> {
    Ok(Json(
        run(store, move |s| remote_worker::claim(s, &input.worker_id)).await?,
    ))
}

async fn read_worker_job(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
    Query(input): Query<WorkerInput>,
) -> Result<Json<Value>> {
    Ok(Json(
        run(store, move |s| {
            remote_worker::read(s, &id, &input.worker_id)
        })
        .await?,
    ))
}

async fn confirm_worker_job(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
    Body(input): Body<remote_worker::ConfirmInput>,
) -> Result<Json<Value>> {
    Ok(Json(
        run(store, move |s| remote_worker::confirm(s, &id, input)).await?,
    ))
}

async fn complete_worker_job(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
    Body(input): Body<CompleteInput>,
) -> Result<Json<Value>> {
    Ok(Json(
        run(store, move |s| remote_worker::complete(s, &id, input)).await?,
    ))
}

fn router_with_worker(
    store: Arc<Store>,
    cad: Option<Arc<CadWorker>>,
    supervisor: Option<Arc<AgentSupervisor>>,
    slicer: Option<Arc<Slicer>>,
) -> Router {
    Router::new()
        .merge(print_queue_routes())
        .merge(slice_tasks::routes())
        .merge(release_routes())
        .merge(crate::projects::routes())
        .merge(crate::message_files::routes())
        .merge(feedback_routes())
        .route("/v1/previews/{id}/approve", post(approve_model))
        .route("/v1/model-approvals/{id}/slices", post(start_slice))
        .route(
            "/v1/sessions/{id}/slices",
            get(list_session_slices).layer(middleware::from_fn(no_store)),
        )
        .route("/v1/slices/{id}", get(read_slice))
        .route("/v1/slices/{id}/confirm", post(confirm_slice))
        .route(
            "/v1/slices/{id}/artifacts/{name}",
            get(download_slice_artifact),
        )
        .route("/health", get(|| async { Json(json!({"status":"ok"})) }))
        .route("/v1/sessions", post(create_session))
        .route(
            "/v1/sessions/{id}",
            get(read_session).layer(middleware::from_fn(no_store)),
        )
        .route("/v1/sessions/{id}/attempts", post(start_attempt))
        .route("/v1/sessions/{id}/managed-attempts", post(start_managed))
        .route("/v1/sessions/{id}/source-edits", post(start_source_edit))
        .route(
            "/v1/sessions/{id}/source-dialogues",
            post(start_source_dialogue),
        )
        .route(
            "/v1/sessions/{id}/sample-recess-edits",
            post(start_recess_edit),
        )
        .route(
            "/v1/attempts/{id}/correct-sample-recess",
            post(correct_recess_edit),
        )
        .route(
            "/v1/previews/{id}/editable-parameters",
            get(read_editable_parameters),
        )
        .route(
            "/v1/sessions/{id}/parameter-edits",
            post(start_parameter_edit),
        )
        .route(
            "/v1/attempts/{id}/correct-parameters",
            post(correct_parameter_edit),
        )
        .route("/v1/sessions/{id}/previews", get(list_previews))
        .route("/v1/sessions/{id}/events", get(list_events))
        .route("/v1/sessions/{id}/events/stream", get(event_stream::http))
        .route("/v1/sessions/{id}/events/ws", get(event_stream::socket))
        .route("/v1/sessions/{id}/events/sse", get(event_stream::sse))
        .route(
            "/v1/sessions/{id}/messages",
            get(list_messages).post(send_message),
        )
        .route(
            "/v1/attempts/{id}",
            get(read_attempt).layer(middleware::from_fn(no_store)),
        )
        .route("/v1/attempts/{id}/checkpoint", post(checkpoint))
        .route("/v1/attempts/{id}/resume", post(resume_attempt))
        .route("/v1/attempts/{id}/replace-agent", post(replace_managed))
        .route("/v1/attempts/{id}/finish", post(finish))
        .route(
            "/v1/sessions/{sid}/attempts/{aid}/stop",
            post(stop_attempt).layer(middleware::from_fn(no_store)),
        )
        .route("/v1/attempts/{id}/previews", post(add_preview))
        .route("/v1/attempts/{id}/events", post(append_event))
        .route(
            "/v1/attempts/{attempt}/previews/{preview}/supplements",
            post(append_supplement).layer(DefaultBodyLimit::max(supplements::REQUEST_LIMIT)),
        )
        .route(
            "/v1/previews/{preview}/supplements/{id}/asset",
            get(supplement_asset),
        )
        .route("/v1/previews/{id}", get(read_preview))
        .route(
            "/v1/previews/{id}/source-version",
            get(read_preview_source).layer(middleware::from_fn(no_store)),
        )
        .route("/v1/previews/{id}/model.stl", get(download_model))
        .route("/v1/previews/{id}/model.glb", get(download_glb))
        .route("/v1/previews/{id}/geometry-index.json", get(download_index))
        .route(
            "/v1/previews/{id}/artifacts/{*name}",
            get(download_artifact),
        )
        .route("/v1/previews/{id}/resolve", post(resolve_reference))
        .route("/v1/previews/{id}/cad-review", post(cad_review))
        .route(
            "/v1/previews/{id}/annotations",
            get(list_annotations).post(annotate),
        )
        .fallback(|| async {
            (
                StatusCode::NOT_FOUND,
                Json(json!({"error":{"code":"not_found","message":"Route not found"}})),
            )
        })
        .layer(DefaultBodyLimit::max(12 * 1024 * 1024))
        .layer(Extension(cad))
        .layer(Extension(supervisor))
        .layer(Extension(slicer))
        .with_state(store)
}

pub(crate) fn agent_socket_router(
    store: Arc<Store>,
    cad: Option<Arc<CadWorker>>,
    attempt_id: &str,
    base_id: Option<&str>,
    source_runner: Option<SourceRunner>,
) -> Router {
    let attempt = format!("/v1/attempts/{attempt_id}");
    let base = base_id.map(|id| format!("/v1/previews/{id}"));
    let checkpoint = format!("{attempt}/checkpoint");
    let events = format!("{attempt}/events");
    let previews = format!("{attempt}/previews");
    let supplement_prefix = format!("{previews}/");
    let build_source = format!("{attempt}/build-source");
    let project_decision = format!("{attempt}/initial-project-decision");
    let source_enabled = source_runner.is_some();
    let mut router = router_with_worker(store.clone(), cad, None, None);
    if let Some(runner) = source_runner {
        router = router
            .merge(
                Router::new()
                    .route(
                        "/v1/attempts/{id}/build-source",
                        post(build_source_candidate),
                    )
                    .layer(DefaultBodyLimit::max(1024 * 1024))
                    .layer(Extension(runner)),
            )
            .merge(
                Router::new()
                    .route(
                        "/v1/attempts/{id}/initial-project-decision",
                        get(project_observation).post(accept_project_decision),
                    )
                    .layer(DefaultBodyLimit::max(8 * 1024))
                    .with_state(store),
            );
    }
    router.layer(middleware::from_fn(move |request: Request, next: Next| {
        let path = request.uri().path();
        let allowed = match *request.method() {
            Method::GET => {
                path == attempt
                    || (source_enabled && base.is_none() && path == project_decision)
                    || base
                        .as_ref()
                        .and_then(|base| path.strip_prefix(base))
                        .is_some_and(|tail| {
                            matches!(tail, "" | "/annotations")
                                || (source_enabled && tail == "/source-version")
                                || tail.starts_with("/artifacts/")
                        })
            }
            Method::POST if base.is_none() => {
                source_enabled
                    && (path == build_source || path == events || path == project_decision)
            }
            Method::POST => {
                (source_enabled && path == build_source)
                    || path == checkpoint
                    || path == previews
                    || path.strip_suffix("/resolve") == base.as_deref()
                    || path == events
                    || path
                        .strip_prefix(&supplement_prefix)
                        .and_then(|tail| tail.strip_suffix("/supplements"))
                        .is_some_and(|preview| uuid::Uuid::parse_str(preview).is_ok())
            }
            _ => false,
        };
        async move {
            if allowed {
                next.run(request).await
            } else {
                Error::new(
                    403,
                    "agent_scope",
                    "Route is outside this Agent's attempt and base preview",
                )
                .into_response()
            }
        }
    }))
}

pub(crate) async fn run<T, F>(store: Arc<Store>, operation: F) -> Result<T>
where
    T: Send + 'static,
    F: FnOnce(&Store) -> Result<T> + Send + 'static,
{
    tokio::task::spawn_blocking(move || operation(&store))
        .await
        .map_err(|e| Error::internal(e.to_string()))?
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Empty {}

async fn create_session(
    State(s): State<Arc<Store>>,
    Body(_): Body<Empty>,
) -> Result<impl IntoResponse> {
    Ok((
        StatusCode::CREATED,
        Json(run(s, Store::create_session).await?),
    ))
}
async fn read_session(
    State(s): State<Arc<Store>>,
    #[cfg(feature = "pcb-inspect")] host: Option<Extension<Arc<pcb_trial::Host>>>,
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    remote: Option<Extension<RemoteMode>>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    if let Some(Extension(mode)) = remote {
        return run(s, move |s| {
            // A selected import can publish a new current preview between polls.
            // Read the session, its root receipt and capabilities from one snapshot.
            let mut conn = s.connection()?;
            let tx = conn.transaction()?;
            #[cfg(feature = "pcb-inspect")]
            let preparing = host.as_ref().is_some_and(|h| h.registering());
            let mut session = model_job::read_session(s, &tx, &id)?;
            if mode.local_initial
                && crate::message_source::local_target(&tx, &id, &session)?.is_some()
            {
                session["local_initial_available"] = json!(true);
            }
            #[cfg(feature = "pcb-inspect")]
            let session = pcb_trial::import::decorate(&tx, &id, session)?;
            #[cfg(feature = "pcb-inspect")]
            let session = match host {
                Some(Extension(host)) => host.capability(&tx, &id, session, preparing)?,
                None => session,
            };
            tx.commit()?;
            Ok(session)
        })
        .await
        .map(Json);
    }
    let mut session = run(s, move |s| s.session(&id)).await?;
    if supervisor.is_some() {
        session["sample_recess_edit_available"] = json!(true);
    }
    if supervisor
        .as_ref()
        .is_some_and(|supervisor| supervisor.scripted_replay())
    {
        session["scripted_replay"] = json!(true);
    }
    Ok(Json(session))
}
async fn read_attempt(
    State(s): State<Arc<Store>>,
    provider: Option<Extension<crate::provider::Provider>>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    let attempt = run(s, move |s| {
        if let Some(Extension(provider)) = provider {
            model_job::read_attempt(s, &id, &provider)
        } else {
            s.attempt(&id)
        }
    })
    .await?;
    Ok(Json(with_edit_details(attempt)))
}

fn with_edit_details(mut attempt: Value) -> Value {
    if let Some(goal) = attempt["goal"]
        .as_str()
        .and_then(|goal| serde_json::from_str::<RecessGoal>(goal).ok())
        && matches!(
            goal.command.as_str(),
            RECESS_COMMAND | SCRIPTED_RECESS_COMMAND
        )
        && let Some(source) = goal.demo
    {
        let depth = goal
            .depth_mm
            .or_else(|| attempt["checkpoint"]["depth_mm"].as_f64());
        attempt["sample_recess_edit"] = json!({
            "message_id": source.message_id,
            "attachment_id": source.attachment_id,
            "depth_mm": depth,
        });
        if goal.command == SCRIPTED_RECESS_COMMAND {
            attempt["sample_recess_edit"]["scripted_replay"] = json!(true);
            if let Some(source) = goal.dialogue.and_then(|input| input.clarification) {
                attempt["sample_recess_edit"]["clarification_of"] = json!(source.attempt_id);
            }
            if let Some(need) = pending_clarification(&attempt) {
                attempt["state"] = json!("awaiting_input");
                attempt["sample_recess_edit"]["clarification"] =
                    json!({"need": need, "message": need.question()});
            }
            if let Some(preview) = ScriptedCheckpoint::archived_preview(&attempt) {
                attempt["sample_recess_edit"]["archived_preview_id"] = json!(preview);
            }
        }
    }
    if let Some(source) = attempt["goal"]
        .as_str()
        .and_then(crate::source_edit::SourceGoal::read)
        .and_then(|goal| goal.message)
    {
        attempt["source_dialogue"] = json!({"message_id":source.message_id});
        if let Some(prior) = source.clarification {
            attempt["source_dialogue"]["clarification_of"] = json!(prior.attempt_id);
        }
    }
    if let Some(need) = pending_clarification(&attempt).filter(|need| need.is_initial_project()) {
        attempt["state"] = json!("awaiting_input");
        let checkpoint = &attempt["checkpoint"];
        let mut clarification = json!({"need":need, "message":need.question()});
        if checkpoint["provider_tool"].is_string()
            || checkpoint["local_initial"]
                .as_str()
                .is_some_and(crate::message_source::local_recipe)
        {
            clarification["message"] = checkpoint["question"].clone();
            clarification["missing"] = checkpoint["missing"].clone();
        }
        attempt["initial_project"] = json!({"clarification":clarification});
    } else if let Some(need) = pending_clarification(&attempt).filter(|need| need.is_source()) {
        attempt["state"] = json!("awaiting_input");
        if attempt["source_dialogue"].is_null() {
            attempt["source_dialogue"] = json!({});
        }
        let question = if need == ClarificationNeed::SourceQuestion {
            attempt["source_dialogue"]["message_id"] = attempt["checkpoint"]["message_id"].clone();
            attempt["checkpoint"]["question"]
                .as_str()
                .unwrap_or(need.question())
        } else {
            need.question()
        };
        attempt["source_dialogue"]["clarification"] = json!({"need":need, "message":question});
    }
    attempt
}
async fn start_attempt(
    State(s): State<Arc<Store>>,
    Path(id): Path<String>,
    Body(input): Body<StartAttempt>,
) -> Result<impl IntoResponse> {
    Ok((
        StatusCode::CREATED,
        Json(run(s, move |s| s.start_attempt(&id, input)).await?),
    ))
}
async fn start_managed(
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    Path(id): Path<String>,
    Body(input): Body<StartAttempt>,
) -> Result<impl IntoResponse> {
    let supervisor = supervisor
        .ok_or_else(|| Error::new(503, "agents_disabled", "Managed Agents are not configured"))?;
    Ok((
        StatusCode::CREATED,
        Json(supervisor.start(id, input).await?),
    ))
}

async fn start_source_edit(
    State(store): State<Arc<Store>>,
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    Path(id): Path<String>,
    Body(input): Body<StartSourceEdit>,
) -> Result<impl IntoResponse> {
    let supervisor = supervisor
        .filter(|manager| manager.scripted_replay())
        .ok_or_else(|| {
            Error::new(
                503,
                "source_edit_disabled",
                "Enable managed local scripted replay",
            )
        })?;
    let sid = id.clone();
    let goal = run(store, move |s| s.source_edit_goal(&sid, input)).await?;
    Ok((StatusCode::CREATED, Json(supervisor.start(id, goal).await?)))
}

async fn start_source_dialogue(
    State(store): State<Arc<Store>>,
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    Path(id): Path<String>,
    Body(input): Body<StartSourceDialogue>,
) -> Result<impl IntoResponse> {
    let supervisor = supervisor
        .filter(|manager| manager.scripted_replay())
        .ok_or_else(|| {
            Error::new(
                503,
                "source_edit_disabled",
                "Enable managed local scripted replay",
            )
        })?;
    let sid = id.clone();
    let goal = run(store, move |s| s.source_dialogue_goal(&sid, input)).await?;
    Ok((StatusCode::CREATED, Json(supervisor.start(id, goal).await?)))
}

async fn build_source_candidate(
    Extension(runner): Extension<SourceRunner>,
    Path(id): Path<String>,
    Body(input): Body<BuildSource>,
) -> Result<impl IntoResponse> {
    let preview = tokio::spawn(async move { runner.build(id, input).await })
        .await
        .map_err(|error| Error::internal(error.to_string()))??;
    Ok((StatusCode::CREATED, Json(preview)))
}

async fn read_editable_parameters(
    State(store): State<Arc<Store>>,
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    remote: Option<Extension<RemoteMode>>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    run(store, move |s| {
        let mut result = s.editable_parameters(&id)?;
        result["manual_rebuild_available"] = json!(if remote.is_some() {
            result["profile"] == RECESS_PARAMETER_PROFILE
                || (result["profile"] == crate::source_parameters::PROFILE
                    && remote_worker::washer_base(s, &*s.connection()?, &id, None)?.is_some())
        } else {
            supervisor.is_some_and(|manager| {
                !result["profile"].is_null()
                    && (result["profile"] != crate::source_parameters::PROFILE
                        || manager.scripted_replay())
            })
        });
        Ok(Json(result))
    })
    .await
}

async fn start_parameter_edit(
    State(store): State<Arc<Store>>,
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    remote: Option<Extension<RemoteMode>>,
    Path(id): Path<String>,
    Body(input): Body<ParameterSubmission<StartParameterEdit>>,
) -> Result<impl IntoResponse> {
    let (created, row) = if remote.is_some() {
        run(store, move |s| remote_worker::enqueue(s, &id, input)).await?
    } else {
        let supervisor = supervisor.ok_or_else(|| {
            Error::new(503, "agents_disabled", "Managed Agents are not configured")
        })?;
        supervisor.start_parameters(id, input).await?
    };
    Ok((
        if created {
            StatusCode::CREATED
        } else {
            StatusCode::OK
        },
        Json(row),
    ))
}

async fn correct_parameter_edit(
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    Path(id): Path<String>,
    Body(input): Body<ParameterSubmission<CorrectParameterEdit>>,
) -> Result<impl IntoResponse> {
    let supervisor = supervisor
        .ok_or_else(|| Error::new(503, "agents_disabled", "Managed Agents are not configured"))?;
    let (created, row) = supervisor.submit_parameter_correction(id, input).await?;
    Ok((
        if created {
            StatusCode::CREATED
        } else {
            StatusCode::OK
        },
        Json(row),
    ))
}

async fn start_recess_edit(
    State(s): State<Arc<Store>>,
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    Path(id): Path<String>,
    Body(input): Body<StartRecessEdit>,
) -> Result<impl IntoResponse> {
    let supervisor = supervisor
        .ok_or_else(|| Error::new(503, "agents_disabled", "Managed Agents are not configured"))?;
    let sid = id.clone();
    let scripted = supervisor.scripted_replay();
    let goal = run(s, move |s| s.recess_edit_goal(&sid, input, scripted)).await?;
    Ok((
        StatusCode::CREATED,
        Json(with_edit_details(supervisor.start(id, goal).await?)),
    ))
}

async fn correct_recess_edit(
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    Path(id): Path<String>,
    Body(input): Body<CorrectRecessEdit>,
) -> Result<impl IntoResponse> {
    let supervisor = supervisor
        .ok_or_else(|| Error::new(503, "agents_disabled", "Managed Agents are not configured"))?;
    Ok((
        StatusCode::CREATED,
        Json(with_edit_details(supervisor.correct(id, input).await?)),
    ))
}

async fn replace_managed(
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    Path(id): Path<String>,
    Body(input): Body<ResumeAttempt>,
) -> Result<impl IntoResponse> {
    let supervisor = supervisor
        .ok_or_else(|| Error::new(503, "agents_disabled", "Managed Agents are not configured"))?;
    Ok((
        StatusCode::CREATED,
        Json(supervisor.replace(id, input).await?),
    ))
}
async fn checkpoint(
    State(s): State<Arc<Store>>,
    Path(id): Path<String>,
    Body(input): Body<Checkpoint>,
) -> Result<Json<Value>> {
    Ok(Json(run(s, move |s| s.checkpoint(&id, input)).await?))
}
async fn resume_attempt(
    State(s): State<Arc<Store>>,
    Path(id): Path<String>,
    Body(input): Body<ResumeAttempt>,
) -> Result<impl IntoResponse> {
    Ok((
        StatusCode::CREATED,
        Json(run(s, move |s| s.resume_attempt(&id, input)).await?),
    ))
}
async fn stop_attempt(
    State(store): State<Arc<Store>>,
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    remote: Option<Extension<RemoteMode>>,
    Path((sid, aid)): Path<(String, String)>,
    Body(raw): Body<Box<serde_json::value::RawValue>>,
) -> Result<impl IntoResponse> {
    // Derived struct deserialization also accepts positional arrays. Require
    // an explicit revision key and keep duplicate-field checking on the wire.
    if !raw.get().trim_start().starts_with('{') {
        return Err(Error::invalid("Stop requires an input_revision object"));
    }
    let input: StopAttempt =
        serde_json::from_str(raw.get()).map_err(|err| Error::invalid(err.to_string()))?;
    if remote.is_some() {
        let receipt = run(store, move |s| {
            model_job::stop(s, &sid, &aid, input.input_revision)
        })
        .await?;
        return Ok((StatusCode::OK, Json(receipt)));
    }
    let supervisor = supervisor
        .ok_or_else(|| Error::new(503, "agents_disabled", "Managed Agents are not configured"))?;
    let receipt = supervisor
        .stop_attempt(&sid, &aid, input.input_revision)
        .await?;
    let status = if receipt["cleanup"] == "pending" {
        StatusCode::ACCEPTED
    } else {
        StatusCode::OK
    };
    Ok((status, Json(receipt)))
}

async fn finish(
    State(s): State<Arc<Store>>,
    Path(id): Path<String>,
    Body(input): Body<FinishAttempt>,
) -> Result<Json<Value>> {
    Ok(Json(run(s, move |s| s.finish(&id, input)).await?))
}
async fn add_preview(
    State(s): State<Arc<Store>>,
    Path(id): Path<String>,
    remote: Option<Extension<RemoteMode>>,
    headers: axum::http::HeaderMap,
    Body(input): Body<PreviewInput>,
) -> Result<impl IntoResponse> {
    let owner = headers
        .get("x-marker-worker-id")
        .map(|value| value.to_str().map(str::to_owned))
        .transpose()
        .map_err(|_| Error::invalid("Invalid Worker identity"))?;
    let preview = run(s, move |s| match (remote, owner) {
        (Some(_), Some(owner)) => s.archive_worker_initial(&id, input, &owner),
        (_, Some(_)) => Err(Error::invalid(
            "Worker publication requires single-worker mode",
        )),
        _ => s.add_preview(&id, input),
    })
    .await?;
    Ok((StatusCode::CREATED, Json(preview)))
}
async fn read_preview(State(s): State<Arc<Store>>, Path(id): Path<String>) -> Result<Json<Value>> {
    Ok(Json(run(s, move |s| s.preview(&id)).await?))
}
async fn read_preview_source(
    State(s): State<Arc<Store>>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    Ok(Json(run(s, move |s| s.preview_source(&id)).await?))
}
async fn list_previews(
    State(s): State<Arc<Store>>,
    Path(id): Path<String>,
) -> Result<Json<Vec<Value>>> {
    Ok(Json(run(s, move |s| s.previews(&id)).await?))
}
async fn download_model(
    State(s): State<Arc<Store>>,
    Path(id): Path<String>,
) -> Result<impl IntoResponse> {
    let (bytes, digest) = run(s, move |s| s.model(&id)).await?;
    Ok((
        [
            (header::CONTENT_TYPE, "model/stl".to_owned()),
            (
                header::CONTENT_DISPOSITION,
                "attachment; filename=\"model.stl\"".to_owned(),
            ),
            (header::ETAG, format!("\"{digest}\"")),
        ],
        bytes,
    ))
}
fn artifact_response((bytes, digest, media_type): (Vec<u8>, String, String)) -> Response {
    (
        [
            (header::CONTENT_TYPE, media_type),
            (header::ETAG, format!("\"{digest}\"")),
            (
                header::CACHE_CONTROL,
                "private, max-age=31536000, immutable".to_owned(),
            ),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff".to_owned()),
        ],
        bytes,
    )
        .into_response()
}

fn private_json(status: StatusCode, value: Value) -> Response {
    (
        status,
        [
            (header::CACHE_CONTROL, "no-store"),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
        ],
        Json(value),
    )
        .into_response()
}

fn feedback_routes() -> Router<Arc<Store>> {
    Router::new()
        .route(
            "/v1/sessions/{sid}/feedback-captures",
            post(create_feedback_capture).layer(DefaultBodyLimit::max(2048)),
        )
        .route(
            "/v1/sessions/{sid}/feedback-captures/{id}",
            get(read_feedback_capture),
        )
        .route(
            "/v1/sessions/{sid}/feedback-captures/{id}/export",
            post(export_feedback_capture).layer(DefaultBodyLimit::max(feedback::REQUEST_LIMIT)),
        )
        .route(
            "/v1/sessions/{sid}/feedback-captures/{id}/discard",
            post(discard_feedback_capture).layer(DefaultBodyLimit::max(128)),
        )
        .route(
            "/v1/sessions/{sid}/feedback-captures/{id}/images",
            post(upload_feedback_image)
                .layer(DefaultBodyLimit::max(feedback_materials::REQUEST_LIMIT)),
        )
        .route(
            "/v1/sessions/{sid}/feedback-captures/{id}/images/{image_id}/asset",
            get(download_feedback_image),
        )
        .route(
            "/v1/sessions/{id}/feedback-actions",
            get(read_feedback_actions)
                .post(record_feedback_action)
                .layer(DefaultBodyLimit::max(2048)),
        )
        .route(
            "/v1/sessions/{id}/feedback",
            post(create_feedback).layer(DefaultBodyLimit::max(feedback::REQUEST_LIMIT)),
        )
        .route("/v1/sessions/{sid}/feedback/{id}", get(read_feedback))
        .route(
            "/v1/sessions/{sid}/feedback/{id}/issue-draft",
            post(preview_feedback_issue)
                .layer(DefaultBodyLimit::max(feedback_issue::REQUEST_LIMIT)),
        )
        .route(
            "/v1/sessions/{sid}/feedback/{id}/bundle",
            get(download_feedback),
        )
        .route_layer(middleware::from_fn(feedback_headers))
}

async fn feedback_headers(request: Request, next: Next) -> Response {
    let mut response = no_store(request, next).await;
    response.headers_mut().insert(
        header::X_CONTENT_TYPE_OPTIONS,
        header::HeaderValue::from_static("nosniff"),
    );
    response
}

async fn create_feedback_capture(
    State(store): State<Arc<Store>>,
    Path(sid): Path<String>,
    Body(input): Body<CaptureInput>,
) -> Result<Response> {
    let (created, value) = run(store, move |store| {
        feedback_capture::create(store, &sid, input)
    })
    .await?;
    Ok(private_json(
        if created {
            StatusCode::CREATED
        } else {
            StatusCode::OK
        },
        value,
    ))
}

async fn read_feedback_capture(
    State(store): State<Arc<Store>>,
    Path((sid, id)): Path<(String, String)>,
) -> Result<Response> {
    Ok(private_json(
        StatusCode::OK,
        run(store, move |store| feedback_capture::read(store, &sid, &id)).await?,
    ))
}

async fn export_feedback_capture(
    State(store): State<Arc<Store>>,
    Path((sid, id)): Path<(String, String)>,
    Body(input): Body<ExportInput>,
) -> Result<Response> {
    let (created, value) = run(store, move |store| {
        feedback_capture::export(store, &sid, &id, input)
    })
    .await?;
    Ok(private_json(
        if created {
            StatusCode::CREATED
        } else {
            StatusCode::OK
        },
        value,
    ))
}

async fn discard_feedback_capture(
    State(store): State<Arc<Store>>,
    Path((sid, id)): Path<(String, String)>,
    Body(_input): Body<DiscardInput>,
) -> Result<Response> {
    Ok(private_json(
        StatusCode::OK,
        run(store, move |store| {
            feedback_discard::discard(store, &sid, &id)
        })
        .await?,
    ))
}

async fn upload_feedback_image(
    State(store): State<Arc<Store>>,
    Path((sid, id)): Path<(String, String)>,
    Body(input): Body<UploadInput>,
) -> Result<Response> {
    let (created, value) = run(store, move |store| {
        feedback_materials::upload(store, &sid, &id, input)
    })
    .await?;
    Ok(private_json(
        if created {
            StatusCode::CREATED
        } else {
            StatusCode::OK
        },
        value,
    ))
}

async fn download_feedback_image(
    State(store): State<Arc<Store>>,
    Path((sid, id, image_id)): Path<(String, String, String)>,
) -> Result<Response> {
    let asset = run(store, move |store| {
        feedback_materials::asset(store, &sid, &id, &image_id)
    })
    .await?;
    Ok(artifact_response(asset))
}

async fn record_feedback_action(
    State(store): State<Arc<Store>>,
    Path(sid): Path<String>,
    Body(input): Body<ActionInput>,
) -> Result<Response> {
    let (created, value) = run(store, move |store| {
        feedback_actions::append(store, &sid, input)
    })
    .await?;
    Ok(private_json(
        if created {
            StatusCode::CREATED
        } else {
            StatusCode::OK
        },
        value,
    ))
}

async fn read_feedback_actions(
    State(store): State<Arc<Store>>,
    Path(sid): Path<String>,
) -> Result<Response> {
    Ok(private_json(
        StatusCode::OK,
        run(store, move |store| feedback_actions::list(store, &sid)).await?,
    ))
}

async fn create_feedback(
    State(store): State<Arc<Store>>,
    Path(sid): Path<String>,
    Body(input): Body<FeedbackInput>,
) -> Result<Response> {
    let (created, value) = run(store, move |store| feedback::create(store, &sid, input)).await?;
    Ok(private_json(
        if created {
            StatusCode::CREATED
        } else {
            StatusCode::OK
        },
        value,
    ))
}

async fn read_feedback(
    State(store): State<Arc<Store>>,
    Path((sid, id)): Path<(String, String)>,
) -> Result<Response> {
    Ok(private_json(
        StatusCode::OK,
        run(store, move |store| feedback::read(store, &sid, &id)).await?,
    ))
}

async fn download_feedback(
    State(store): State<Arc<Store>>,
    Path((sid, id)): Path<(String, String)>,
) -> Result<Response> {
    let (bytes, digest) = run(store, move |store| feedback::download(store, &sid, &id)).await?;
    Ok((
        [
            (header::CONTENT_TYPE, "application/gzip".to_owned()),
            (
                header::CONTENT_DISPOSITION,
                "attachment; filename=\"feedback.tar.gz\"".to_owned(),
            ),
            (header::CACHE_CONTROL, "no-store".to_owned()),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff".to_owned()),
            (header::ETAG, format!("\"{digest}\"")),
        ],
        bytes,
    )
        .into_response())
}

async fn preview_feedback_issue(
    State(store): State<Arc<Store>>,
    Path((sid, id)): Path<(String, String)>,
    Body(input): Body<DraftInput>,
) -> Result<Response> {
    let disposition = if input.download {
        "attachment"
    } else {
        "inline"
    };
    let bytes = run(store, move |store| {
        feedback_issue::preview(store, &sid, &id, input)
    })
    .await?;
    Ok((
        [
            (
                header::CONTENT_TYPE,
                "text/markdown; charset=utf-8".to_owned(),
            ),
            (
                header::CONTENT_DISPOSITION,
                format!("{disposition}; filename=\"issue-draft.md\""),
            ),
            (header::CACHE_CONTROL, "no-store".to_owned()),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff".to_owned()),
        ],
        bytes,
    )
        .into_response())
}
async fn download_glb(State(s): State<Arc<Store>>, Path(id): Path<String>) -> Result<Response> {
    Ok(artifact_response(
        run(s, move |s| s.artifact(&id, "model.glb")).await?,
    ))
}
async fn download_index(State(s): State<Arc<Store>>, Path(id): Path<String>) -> Result<Response> {
    Ok(artifact_response(
        run(s, move |s| s.artifact(&id, "geometry-index.json")).await?,
    ))
}
async fn download_artifact(
    State(s): State<Arc<Store>>,
    Path((id, name)): Path<(String, String)>,
) -> Result<Response> {
    Ok(artifact_response(
        run(s, move |s| s.artifact(&id, &name)).await?,
    ))
}
async fn resolve_reference(
    State(s): State<Arc<Store>>,
    Path(id): Path<String>,
    Body(reference): Body<GeometryReference>,
) -> Result<Json<Value>> {
    Ok(Json(
        run(s, move |s| s.resolve_reference(&id, reference)).await?,
    ))
}
async fn cad_review(
    State(store): State<Arc<Store>>,
    Extension(worker): Extension<Option<Arc<CadWorker>>>,
    Path(id): Path<String>,
    Body(input): Body<CadReviewInput>,
) -> Response {
    let mut context = json!({"status":"error","preview_id":id});
    if let CadReviewInput::Section {
        section_id,
        revision,
        ..
    }
    | CadReviewInput::ComparisonSection {
        section_id,
        revision,
        ..
    } = &input
    {
        context["section_id"] = json!(section_id);
        context["revision"] = json!(revision);
    }
    let result = match worker {
        Some(worker) => worker.query(store, id, input).await,
        None => Err(Error::new(
            503,
            "cad_unavailable",
            "CAD worker is not configured",
        )),
    };
    match result {
        Ok(result) => Json(result).into_response(),
        Err(error) => {
            let status =
                StatusCode::from_u16(error.status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
            context["error"] = json!({"code":error.code,"message":error.message});
            (status, Json(context)).into_response()
        }
    }
}
async fn annotate(
    State(s): State<Arc<Store>>,
    Path(id): Path<String>,
    Body(input): Body<AnnotationInput>,
) -> Result<impl IntoResponse> {
    Ok((
        StatusCode::CREATED,
        Json(run(s, move |s| s.annotate(&id, input)).await?),
    ))
}
async fn list_annotations(
    State(s): State<Arc<Store>>,
    Path(id): Path<String>,
) -> Result<Json<Vec<Value>>> {
    Ok(Json(run(s, move |s| s.annotations(&id)).await?))
}
async fn append_supplement(
    State(store): State<Arc<Store>>,
    Extension(cad): Extension<Option<Arc<CadWorker>>>,
    Path((attempt, preview)): Path<(String, String)>,
    Body(input): Body<SupplementInput>,
) -> Result<impl IntoResponse> {
    let (created, event) = supplements::append(store, cad, attempt, preview, input).await?;
    Ok((
        if created {
            StatusCode::CREATED
        } else {
            StatusCode::OK
        },
        Json(event),
    ))
}

async fn supplement_asset(
    State(store): State<Arc<Store>>,
    Path((preview, id)): Path<(String, String)>,
) -> Result<Response> {
    Ok(artifact_response(
        run(store, move |s| supplements::asset(s, &preview, &id)).await?,
    ))
}

async fn append_event(
    State(s): State<Arc<Store>>,
    Path(id): Path<String>,
    Body(input): Body<EventInput>,
) -> Result<impl IntoResponse> {
    Ok((
        StatusCode::CREATED,
        Json(run(s, move |s| s.append_event(&id, input)).await?),
    ))
}
#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
struct Cursor {
    #[serde(default)]
    after: i64,
}
async fn list_events(
    State(s): State<Arc<Store>>,
    Path(id): Path<String>,
    query: std::result::Result<Query<Cursor>, axum::extract::rejection::QueryRejection>,
) -> Result<Json<Vec<Value>>> {
    let Query(cursor) = query.map_err(|e| Error::new(400, "bad_input", e.body_text()))?;
    Ok(Json(run(s, move |s| s.events(&id, cursor.after)).await?))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ApproveModel {
    manifest_sha256: String,
}

async fn approve_model(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
    Body(input): Body<ApproveModel>,
) -> Result<Json<Value>> {
    Ok(Json(
        run(store, move |s| s.approve_model(&id, &input.manifest_sha256)).await?,
    ))
}

async fn start_slice(
    State(store): State<Arc<Store>>,
    Extension(slicer): Extension<Option<Arc<Slicer>>>,
    Path(id): Path<String>,
    Body(input): Body<SliceRequest>,
) -> Result<impl IntoResponse> {
    Ok((
        StatusCode::ACCEPTED,
        Json(Slicer::start(slicer, store, id, input).await?),
    ))
}

async fn read_slice(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    Ok(Json(run(store, move |s| s.get_slice(&id)).await?))
}

async fn list_session_slices(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
    query: std::result::Result<Query<SlicePage>, axum::extract::rejection::QueryRejection>,
) -> Result<Json<Value>> {
    let Query(page) = query.map_err(|error| Error::new(400, "bad_input", error.body_text()))?;
    Ok(Json(
        run(store, move |s| s.list_session_slices(&id, page)).await?,
    ))
}

async fn confirm_slice(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
    Body(input): Body<ConfirmationInput>,
) -> Result<Json<Value>> {
    Ok(Json(
        run(store, move |s| s.confirm_slice(&id, input)).await?,
    ))
}

async fn download_slice_artifact(
    State(store): State<Arc<Store>>,
    Path((id, name)): Path<(String, String)>,
) -> Result<Response> {
    Ok(artifact_response(
        run(store, move |s| s.slice_artifact(&id, &name)).await?,
    ))
}

fn print_queue_routes() -> Router<Arc<Store>> {
    Router::new()
        .route("/v1/print-queue", get(list_print_queue).post(enqueue_print))
        .route("/v1/print-queue/{id}", get(read_print_queue_item))
        .route("/v1/print-queue/{id}/cancel", post(cancel_print_queue_item))
        .route(
            "/v1/print-queue/{id}/artifacts/{name}",
            get(download_queued_artifact),
        )
        .route_layer(middleware::from_fn(no_store))
}

pub(crate) async fn no_store(request: Request, next: Next) -> Response {
    let mut response = next.run(request).await;
    response.headers_mut().insert(
        header::CACHE_CONTROL,
        header::HeaderValue::from_static("no-store"),
    );
    response
}

fn release_routes() -> Router<Arc<Store>> {
    Router::new()
        .route("/v1/sessions/{id}/releases", post(publish_release))
        .route("/v1/releases", get(list_releases))
        .route("/v1/releases/{id}", get(read_release))
        .route("/v1/releases/{id}/3mf", get(download_release))
        .route_layer(middleware::from_fn(no_store))
}

async fn publish_release(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
    Body(selection): Body<ReleaseSelection>,
) -> Result<impl IntoResponse> {
    let (created, release) = run(store, move |s| s.publish_release(id, selection)).await?;
    Ok((
        if created {
            StatusCode::CREATED
        } else {
            StatusCode::OK
        },
        Json(release),
    ))
}

async fn list_releases(
    State(store): State<Arc<Store>>,
    query: std::result::Result<Query<ReleasePage>, axum::extract::rejection::QueryRejection>,
) -> Result<Json<Value>> {
    let Query(page) = query.map_err(|e| Error::new(400, "bad_input", e.body_text()))?;
    Ok(Json(run(store, move |s| s.list_releases(page)).await?))
}

async fn read_release(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    Ok(Json(run(store, move |s| s.get_release(&id)).await?))
}

async fn download_release(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
) -> Result<Response> {
    let (version, bytes, digest, media_type) = run(store, move |s| s.release_3mf(&id)).await?;
    let mut response = artifact_response((bytes, digest, media_type));
    let filename =
        header::HeaderValue::from_str(&format!("attachment; filename=\"marker-{version}.3mf\""))
            .map_err(|_| Error::internal("Invalid release filename"))?;
    response
        .headers_mut()
        .insert(header::CONTENT_DISPOSITION, filename);
    Ok(response)
}

async fn enqueue_print(
    State(store): State<Arc<Store>>,
    Body(selection): Body<QueueSelection>,
) -> Result<impl IntoResponse> {
    let (created, record) = run(store, move |s| s.enqueue_print(selection)).await?;
    let status = if created {
        StatusCode::CREATED
    } else {
        StatusCode::OK
    };
    Ok((status, Json(record)))
}

async fn list_print_queue(
    State(store): State<Arc<Store>>,
    query: std::result::Result<Query<QueuePage>, axum::extract::rejection::QueryRejection>,
) -> Result<Json<Value>> {
    let Query(page) = query.map_err(|e| Error::new(400, "bad_input", e.body_text()))?;
    Ok(Json(run(store, move |s| s.list_queue(page)).await?))
}

async fn read_print_queue_item(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    Ok(Json(run(store, move |s| s.get_queue_item(&id)).await?))
}

async fn cancel_print_queue_item(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
    Body(_): Body<Empty>,
) -> Result<Json<Value>> {
    Ok(Json(run(store, move |s| s.cancel_queue_item(&id)).await?))
}

async fn download_queued_artifact(
    State(store): State<Arc<Store>>,
    Path((id, name)): Path<(String, String)>,
) -> Result<Response> {
    let mut response = artifact_response(run(store, move |s| s.queue_artifact(&id, &name)).await?);
    response.headers_mut().insert(
        header::CONTENT_DISPOSITION,
        header::HeaderValue::from_static("attachment"),
    );
    Ok(response)
}

type WorkerChat = (
    Option<Extension<RemoteMode>>,
    Option<Extension<crate::provider::Provider>>,
);

type ChatServices = (
    Extension<Option<Arc<CadWorker>>>,
    Extension<Option<Arc<AgentSupervisor>>>,
);

async fn send_message(
    State(store): State<Arc<Store>>,
    (Extension(worker), Extension(supervisor)): ChatServices,
    Path(id): Path<String>,
    (remote, provider): WorkerChat,
    #[cfg(feature = "pcb-inspect")] host: Option<Extension<Arc<pcb_trial::Host>>>,
    headers: axum::http::HeaderMap,
    Body(input): Body<MessageInput>,
) -> Result<impl IntoResponse> {
    if input.file_action.is_some() {
        if remote.is_some() || supervisor.as_ref().is_none_or(|s| s.scripted_replay()) {
            return Err(Error::new(
                403,
                "managed_required",
                "请使用本机受管工作台导入 FreeCAD 工程或构建源码。",
            ));
        }
        #[cfg(feature = "pcb-inspect")]
        if input.pcb_trial.is_some() || input.pocket_create.is_some() {
            return Err(Error::invalid("文件构建不能附带其他试算请求。"));
        }
        crate::provider::Provider::authorize_file(provider.as_ref().map(|p| &p.0), &headers)?;
    }
    if input.local_initial.is_some() {
        // No provider lookup, including after a failed or expired authorization.
        if headers.contains_key("x-provider-version")
            || headers.contains_key("x-selected-agent")
            || headers.contains_key("x-workbench-access")
            || !remote.as_ref().is_some_and(|r| r.0.local_initial)
        {
            return Err(crate::message_source::local_unavailable());
        }
        #[cfg(feature = "pcb-inspect")]
        if input.pcb_trial.is_some() || input.pocket_create.is_some() {
            return Err(crate::message_source::local_unavailable());
        }
    }
    // Keep admission alive on disconnect. Trial admission reads a committed
    // receipt before consulting the settings or projecting a second time.
    #[cfg(feature = "pcb-inspect")]
    if input.pcb_trial.is_some() || input.pocket_create.is_some() {
        let (created, receipt) = tokio::spawn(conversation::send_trial(
            store,
            worker,
            id,
            input,
            host.map(|Extension(h)| h),
            provider.map(|Extension(p)| p),
            headers,
        ))
        .await
        .map_err(|_| Error::internal("PCB admission interrupted"))??;
        return Ok(message_response(created, receipt));
    }
    if headers.contains_key("x-selected-agent")
        || (headers.contains_key("x-provider-version")
            && provider.as_ref().is_some_and(|p| p.0.selected_only))
    {
        return Err(Error::new(
            403,
            "provider_off",
            "此模型设置仅用于已授权会话的选区试算。",
        ));
    }
    let config = if input.local_initial.is_some() || input.file_action.is_some() {
        None
    } else {
        provider
            .map(|Extension(p)| p.selected(&headers))
            .transpose()?
            .flatten()
    };
    let (created, message) = if let Some(Extension(mode)) = remote {
        tokio::spawn(async move {
            let (created, record) = conversation::send_with_remote(
                store.clone(),
                worker,
                id,
                input,
                supervisor,
                Some(mode),
                config.clone(),
            )
            .await?;
            if created
                && let Some(c) = config
                && (record["source_dispatch"]["base_preview_id"].is_null()
                    || record["source_dispatch"]["decision"] == "provider_parameter")
                && let Some(aid) = record["source_dispatch"]["attempt_id"].as_str()
            {
                crate::provider::dispatch(
                    store,
                    aid.to_owned(),
                    c,
                    !record["source_dispatch"]["base_preview_id"].is_null(),
                )
                .await?;
            }
            Ok::<_, Error>((created, record))
        })
        .await
        .map_err(|_| Error::internal("Provider task interrupted"))??
    } else if config.is_some() {
        conversation::send_with_remote(store, worker, id, input, supervisor, None, config).await?
    } else {
        conversation::send(store, worker, id, input, supervisor).await?
    };
    Ok(message_response(created, message))
}

fn message_response(created: bool, message: Value) -> (StatusCode, Json<Value>) {
    let status = if created {
        StatusCode::CREATED
    } else {
        StatusCode::OK
    };
    (status, Json(message))
}

async fn project_observation(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    run(store, move |store| store.project_observation(&id))
        .await
        .map(Json)
}

async fn accept_project_decision(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
    Body(input): Body<ProjectDecisionInput>,
) -> Result<Json<Option<crate::source_project::ProjectGoal>>> {
    run(store, move |store| {
        store.accept_project_decision(&id, input)
    })
    .await
    .map(Json)
}

async fn list_messages(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
    query: std::result::Result<Query<Cursor>, axum::extract::rejection::QueryRejection>,
) -> Result<Json<Vec<Value>>> {
    let Query(cursor) = query.map_err(|error| Error::new(400, "bad_input", error.body_text()))?;
    Ok(Json(
        run(store, move |store| {
            conversation::list(store, &id, cursor.after)
        })
        .await?,
    ))
}
