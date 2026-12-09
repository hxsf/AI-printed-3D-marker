use crate::{
    agent_supervisor::AgentSupervisor,
    contract::*,
    print_queue::{QueuePage, QueueSelection},
    slicing::{ConfirmationInput, SlicePlan, Slicer},
    store::{Error, Result, Store},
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
use std::sync::Arc;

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
    router_managed(store, None)
}

pub fn router_managed(store: Arc<Store>, supervisor: Option<Arc<AgentSupervisor>>) -> Router {
    router_with_slicing(store, supervisor, None)
}

pub fn router_with_slicing(
    store: Arc<Store>,
    supervisor: Option<Arc<AgentSupervisor>>,
    slicer: Option<Arc<Slicer>>,
) -> Router {
    Router::new()
        .merge(print_queue_routes())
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
        .route("/v1/sessions/{id}/previews", get(list_previews))
        .route("/v1/sessions/{id}/events", get(list_events))
        .route("/v1/attempts/{id}", get(read_attempt))
        .route("/v1/attempts/{id}/checkpoint", post(checkpoint))
        .route("/v1/attempts/{id}/resume", post(resume_attempt))
        .route("/v1/attempts/{id}/replace-agent", post(replace_managed))
        .route("/v1/attempts/{id}/finish", post(finish))
        .route("/v1/attempts/{id}/previews", post(add_preview))
        .route("/v1/attempts/{id}/events", post(append_event))
        .route("/v1/previews/{id}", get(read_preview))
        .route("/v1/previews/{id}/model.stl", get(download_model))
        .route("/v1/previews/{id}/model.glb", get(download_glb))
        .route("/v1/previews/{id}/geometry-index.json", get(download_index))
        .route(
            "/v1/previews/{id}/artifacts/{*name}",
            get(download_artifact),
        )
        .route("/v1/previews/{id}/resolve", post(resolve_reference))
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
        .layer(Extension(supervisor))
        .layer(Extension(slicer))
        .with_state(store)
}

pub(crate) fn agent_socket_router(store: Arc<Store>, attempt_id: &str, base_id: &str) -> Router {
    let attempt = format!("/v1/attempts/{attempt_id}");
    let base = format!("/v1/previews/{base_id}");
    let artifacts = format!("{base}/artifacts/");
    let annotations = format!("{base}/annotations");
    let resolve = format!("{base}/resolve");
    let checkpoint = format!("{attempt}/checkpoint");
    let previews = format!("{attempt}/previews");
    router(store).layer(middleware::from_fn(move |request: Request, next: Next| {
        let path = request.uri().path();
        let allowed = match *request.method() {
            Method::GET => {
                path == attempt
                    || path == base
                    || path == annotations
                    || path.starts_with(&artifacts)
            }
            Method::POST => path == checkpoint || path == previews || path == resolve,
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

async fn run<T, F>(store: Arc<Store>, operation: F) -> Result<T>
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
async fn read_session(State(s): State<Arc<Store>>, Path(id): Path<String>) -> Result<Json<Value>> {
    Ok(Json(run(s, move |s| s.session(&id)).await?))
}
async fn read_attempt(State(s): State<Arc<Store>>, Path(id): Path<String>) -> Result<Json<Value>> {
    Ok(Json(run(s, move |s| s.attempt(&id)).await?))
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
        .route_layer(middleware::from_fn(queue_no_store))
}

async fn queue_no_store(request: Request, next: Next) -> Response {
    let mut response = next.run(request).await;
    response.headers_mut().insert(
        header::CACHE_CONTROL,
        header::HeaderValue::from_static("no-store"),
    );
    response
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
