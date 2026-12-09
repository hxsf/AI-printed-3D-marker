use crate::{
    agent_supervisor::AgentSupervisor,
    cad_review::CadWorker,
    contract::*,
    conversation::{self, MessageInput},
    print_queue::{QueuePage, QueueSelection},
    releases::{ReleasePage, ReleaseSelection},
    slicing::{ConfirmationInput, SlicePlan, Slicer},
    source_edit::{BuildSource, StartSourceDialogue, StartSourceEdit},
    source_project::StartSourceProject,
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

impl IntoResponse for Error {
    fn into_response(self) -> Response {
        (
            StatusCode::from_u16(self.status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR),
            Json(json!({"error":{"code":self.code,"message":self.message}})),
        )
            .into_response()
    }
}

// Keep malformed JSON/type errors in the same documented envelope as domain errors.
pub struct Body<T>(T);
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
    router_with_worker(store, cad, supervisor, slicer)
}

fn router_with_worker(
    store: Arc<Store>,
    cad: Option<Arc<CadWorker>>,
    supervisor: Option<Arc<AgentSupervisor>>,
    slicer: Option<Arc<Slicer>>,
) -> Router {
    Router::new()
        .merge(print_queue_routes())
        .merge(release_routes())
        .route("/v1/previews/{id}/approve", post(approve_model))
        .route("/v1/model-approvals/{id}/slices", post(start_slice))
        .route("/v1/slices/{id}", get(read_slice))
        .route("/v1/slices/{id}/confirm", post(confirm_slice))
        .route(
            "/v1/slices/{id}/artifacts/{name}",
            get(download_slice_artifact),
        )
        .route("/health", get(|| async { Json(json!({"status":"ok"})) }))
        .route("/v1/sessions", post(create_session))
        .route("/v1/sessions/{id}", get(read_session))
        .route("/v1/sessions/{id}/attempts", post(start_attempt))
        .route("/v1/sessions/{id}/managed-attempts", post(start_managed))
        .route("/v1/sessions/{id}/source-edits", post(start_source_edit))
        .route(
            "/v1/sessions/{id}/source-projects",
            post(start_source_project),
        )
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
        .route(
            "/v1/sessions/{id}/messages",
            get(list_messages).post(send_message),
        )
        .route("/v1/attempts/{id}", get(read_attempt))
        .route("/v1/attempts/{id}/checkpoint", post(checkpoint))
        .route("/v1/attempts/{id}/resume", post(resume_attempt))
        .route("/v1/attempts/{id}/replace-agent", post(replace_managed))
        .route("/v1/attempts/{id}/finish", post(finish))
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
    source_runner: Option<Arc<AgentSupervisor>>,
) -> Router {
    let attempt = format!("/v1/attempts/{attempt_id}");
    let base = base_id.map(|id| format!("/v1/previews/{id}"));
    let checkpoint = format!("{attempt}/checkpoint");
    let events = format!("{attempt}/events");
    let previews = format!("{attempt}/previews");
    let supplement_prefix = format!("{previews}/");
    let build_source = format!("{attempt}/build-source");
    let source_enabled = source_runner.is_some();
    let mut router = router_with_worker(store, cad, None, None);
    if let Some(runner) = source_runner {
        router = router.merge(
            Router::new()
                .route(
                    "/v1/attempts/{id}/build-source",
                    post(build_source_candidate),
                )
                .layer(DefaultBodyLimit::max(1024 * 1024))
                .layer(Extension(runner)),
        );
    }
    router.layer(middleware::from_fn(move |request: Request, next: Next| {
        let path = request.uri().path();
        let allowed = match *request.method() {
            Method::GET => {
                path == attempt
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
                source_enabled && (path == build_source || path == events)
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
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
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
async fn read_attempt(State(s): State<Arc<Store>>, Path(id): Path<String>) -> Result<Json<Value>> {
    Ok(Json(with_edit_details(
        run(s, move |s| s.attempt(&id)).await?,
    )))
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
    if let Some(need) = pending_clarification(&attempt).filter(|need| need.is_source()) {
        attempt["state"] = json!("awaiting_input");
        attempt["source_dialogue"] =
            json!({"clarification": {"need": need, "message": need.question()}});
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

async fn start_source_project(
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    Path(id): Path<String>,
    Body(input): Body<StartSourceProject>,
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
    Ok((
        StatusCode::CREATED,
        Json(supervisor.start(id, input.plan()?).await?),
    ))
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
    Extension(supervisor): Extension<Arc<AgentSupervisor>>,
    Path(id): Path<String>,
    Body(input): Body<BuildSource>,
) -> Result<impl IntoResponse> {
    let preview = tokio::spawn(async move { supervisor.build_source(id, input).await })
        .await
        .map_err(|error| Error::internal(error.to_string()))??;
    Ok((StatusCode::CREATED, Json(preview)))
}

async fn read_editable_parameters(
    State(store): State<Arc<Store>>,
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    let mut result = run(store, move |s| s.editable_parameters(&id)).await?;
    result["manual_rebuild_available"] =
        json!(supervisor.is_some() && !result["profile"].is_null());
    Ok(Json(result))
}

async fn start_parameter_edit(
    State(store): State<Arc<Store>>,
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    Path(id): Path<String>,
    Body(input): Body<StartParameterEdit>,
) -> Result<impl IntoResponse> {
    let supervisor = supervisor
        .ok_or_else(|| Error::new(503, "agents_disabled", "Managed Agents are not configured"))?;
    let sid = id.clone();
    let goal = run(store, move |s| s.parameter_edit_goal(&sid, input)).await?;
    Ok((StatusCode::CREATED, Json(supervisor.start(id, goal).await?)))
}

async fn correct_parameter_edit(
    Extension(supervisor): Extension<Option<Arc<AgentSupervisor>>>,
    Path(id): Path<String>,
    Body(input): Body<CorrectParameterEdit>,
) -> Result<impl IntoResponse> {
    let supervisor = supervisor
        .ok_or_else(|| Error::new(503, "agents_disabled", "Managed Agents are not configured"))?;
    Ok((
        StatusCode::CREATED,
        Json(supervisor.correct_parameters(id, input).await?),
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
    Body(input): Body<PreviewInput>,
) -> Result<impl IntoResponse> {
    Ok((
        StatusCode::CREATED,
        Json(run(s, move |s| s.add_preview(&id, input)).await?),
    ))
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
    let Query(cursor) = query.map_err(|e| Error {
        status: 400,
        code: "bad_input",
        message: e.body_text(),
    })?;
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
    Body(plan): Body<SlicePlan>,
) -> Result<impl IntoResponse> {
    let slicer = slicer.ok_or_else(|| {
        Error::new(
            503,
            "slicer_disabled",
            "Bambu Studio slicing is not configured",
        )
    })?;
    Ok((
        StatusCode::ACCEPTED,
        Json(slicer.start(store, id, plan).await?),
    ))
}

async fn read_slice(
    State(store): State<Arc<Store>>,
    Path(id): Path<String>,
) -> Result<Json<Value>> {
    Ok(Json(run(store, move |s| s.get_slice(&id)).await?))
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

async fn no_store(request: Request, next: Next) -> Response {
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

async fn send_message(
    State(store): State<Arc<Store>>,
    Extension(worker): Extension<Option<Arc<CadWorker>>>,
    Path(id): Path<String>,
    Body(input): Body<MessageInput>,
) -> Result<impl IntoResponse> {
    let (created, message) = conversation::send(store, worker, id, input).await?;
    let status = if created {
        StatusCode::CREATED
    } else {
        StatusCode::OK
    };
    Ok((status, Json(message)))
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
