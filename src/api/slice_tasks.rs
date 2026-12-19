//! Session-scoped slice discovery. These rows describe jobs, not verified
//! archives. Opening a result still goes through the existing receipt checks.
use super::{no_store, run};
use crate::store::{Error, Result, Store};
use axum::{
    Json, Router,
    extract::{Path, Query, State, rejection::QueryRejection},
    middleware,
    routing::get,
};
use rusqlite::{Connection, OptionalExtension, Row, params};
use serde::Deserialize;
use serde_json::{Value, json};
use std::sync::Arc;
use uuid::Uuid;

pub(super) fn routes() -> Router<Arc<Store>> {
    Router::new()
        .route("/v1/sessions/{id}/slice-jobs", get(list))
        .route("/v1/sessions/{id}/slice-jobs/{slice_id}", get(read))
        .route_layer(middleware::from_fn(no_store))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Page {
    project_id: Option<String>,
    after: Option<String>,
    limit: Option<usize>,
    // The workbench already has a directory for ready archives.
    include_ready: Option<bool>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Scope {
    project_id: Option<String>,
}

fn bad_query(error: QueryRejection) -> Error {
    Error::new(400, "bad_input", error.body_text())
}

// A standalone session has no project. Never infer ownership from a project's
// default session, a frozen starting preview or the current candidate.
fn owner(conn: &Connection, sid: &str, expected: Option<&str>) -> Result<Option<String>> {
    conn.query_row(
        "SELECT m.project_id FROM sessions s
         LEFT JOIN project_sessions m ON m.session_id=s.id
         WHERE s.id=?1 AND (?2 IS NULL OR m.project_id=?2)",
        params![sid, expected],
        |row| row.get(0),
    )
    .optional()?
    .ok_or_else(Error::missing)
}

const TASK: &str = "SELECT j.id, p.id, p.input_revision, j.state, j.failure
    FROM slice_jobs j
    JOIN model_approvals a ON a.id=j.approval_id
    JOIN previews p ON p.id=a.preview_id
    WHERE p.session_id=?1";

fn task(row: &Row<'_>, sid: &str, project: Option<&str>) -> rusqlite::Result<Value> {
    let failure = row.get::<_, Option<String>>(4)?;
    let code = failure
        .as_deref()
        .filter(|code| matches!(*code, "slice_interrupted" | "slice_worker_failed"));
    Ok(json!({
        "project_id": project, "session_id": sid, "slice_id": row.get::<_, String>(0)?,
        "preview_id": row.get::<_, String>(1)?, "input_revision": row.get::<_, i64>(2)?,
        "state": row.get::<_, String>(3)?, "failure_code": code,
    }))
}

async fn list(
    State(store): State<Arc<Store>>,
    Path(sid): Path<String>,
    query: std::result::Result<Query<Page>, QueryRejection>,
) -> Result<Json<Value>> {
    let Query(page) = query.map_err(bad_query)?;
    let limit = page.limit.unwrap_or(100);
    if !(1..=1000).contains(&limit) {
        return Err(Error::invalid("Slice limit must be 1 to 1000"));
    }
    let after = page
        .after
        .map(|id| {
            Uuid::parse_str(&id)
                .map(|uuid| uuid.to_string())
                .map_err(|_| Error::invalid("Slice cursor must be a UUID"))
        })
        .transpose()?
        .unwrap_or_default();
    run(store, move |store| {
        let conn = store.connection()?;
        let project = owner(&conn, &sid, page.project_id.as_deref())?;
        let mut statement = conn.prepare(&format!(
            "{TASK} AND j.id>?2 AND (?3 OR j.state!='ready') ORDER BY j.id LIMIT ?4"
        ))?;
        let mut items = statement
            .query_map(
                params![sid, after, page.include_ready.unwrap_or(true), limit + 1],
                |row| task(row, &sid, project.as_deref()),
            )?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let next = (items.len() > limit).then(|| items[limit - 1]["slice_id"].clone());
        items.truncate(limit);
        Ok(Json(json!({"items": items, "next_after": next})))
    })
    .await
}

async fn read(
    State(store): State<Arc<Store>>,
    Path((sid, id)): Path<(String, String)>,
    query: std::result::Result<Query<Scope>, QueryRejection>,
) -> Result<Json<Value>> {
    let Query(scope) = query.map_err(bad_query)?;
    run(store, move |store| {
        let conn = store.connection()?;
        let project = owner(&conn, &sid, scope.project_id.as_deref())?;
        let record = conn
            .query_row(&format!("{TASK} AND j.id=?2"), params![sid, id], |row| {
                task(row, &sid, project.as_deref())
            })
            .optional()?
            .ok_or_else(Error::missing)?;
        Ok(Json(record))
    })
    .await
}
