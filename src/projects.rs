//! Local project directory. The existing session, preview and attempt contracts
//! retain their own IDs and ownership. No inferred membership or shared Git head.
use crate::{
    api::{Body, no_store, run},
    message_files::FileReceipt,
    snapshot::{hash, verify_file},
    source_git::{SourceTree, verified_tree},
    store::{Error, Result, Store, insert_session, text},
};
use axum::{
    Json, Router,
    extract::{DefaultBodyLimit, Path, Query, State, rejection::QueryRejection},
    http::StatusCode,
    middleware,
    response::IntoResponse,
    routing::get,
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::sync::Arc;
use uuid::Uuid;

pub(crate) fn routes() -> Router<Arc<Store>> {
    Router::new()
        .route("/v1/projects", get(list_projects).post(create_project))
        .route("/v1/unassigned-sessions", get(list_unassigned))
        .route("/v1/projects/{pid}", get(read_project))
        .route(
            "/v1/projects/{pid}/sessions",
            get(list_sessions).post(add_session),
        )
        .route("/v1/projects/{pid}/sessions/{sid}", get(read_member))
        .route_layer(DefaultBodyLimit::max(4096))
        .route_layer(middleware::from_fn(no_store))
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum Start {
    Blank {},
    Archive {
        source_project_id: Option<String>,
        source_session_id: String,
        preview_id: String,
        source_commit_id: String,
        manifest_sha256: String,
    },
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CreateProject {
    submission_id: String,
    name: Option<String>,
    session_name: Option<String>,
    start: Start,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AddSession {
    submission_id: String,
    source_start: Option<Start>,
    name: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Page<T> {
    before: Option<T>,
    limit: Option<usize>,
}

type PageQuery<T = i64> = std::result::Result<Query<Page<T>>, QueryRejection>;

fn pagination<T>(query: PageQuery<T>) -> Result<(Option<T>, usize)> {
    let Query(page) = query.map_err(|e| Error::new(400, "bad_input", e.body_text()))?;
    let limit = page.limit.unwrap_or(20);
    if !(1..=50).contains(&limit) {
        return Err(Error::invalid("Use limit 1..=50"));
    }
    Ok((page.before, limit))
}

fn canonical_uuid(value: &str) -> bool {
    Uuid::parse_str(value).is_ok_and(|v| v.to_string() == value)
}

fn validate(submission: &str, name: &str) -> Result<()> {
    if !canonical_uuid(submission) {
        return Err(Error::invalid("submission_id must be a canonical UUID"));
    }
    text(name, "name", 128)?;
    if name.chars().any(char::is_control) {
        return Err(Error::invalid(
            "Project and session names must be single line",
        ));
    }
    Ok(())
}

fn conflict() -> Error {
    Error::new(
        409,
        "submission_conflict",
        "This submission already created a different project or session",
    )
}

fn invalid_start() -> Error {
    Error::reference(
        "Select the exact source project, session, bound preview, manifest and source commit",
    )
}

fn unavailable() -> Error {
    Error::new(
        409,
        "archive_unavailable",
        "The selected archive no longer matches its frozen bytes",
    )
}

// A frozen reference grants no new write authority. In particular this never
// assigns a foreign preview to sessions.current_preview_id or copies an asset.
fn verify_start(store: &Store, conn: &Connection, start: &Start) -> Result<Option<SourceTree>> {
    let Start::Archive {
        source_project_id,
        source_session_id,
        preview_id,
        source_commit_id,
        manifest_sha256,
    } = start
    else {
        return Ok(None);
    };
    let matches: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM previews p
           JOIN preview_snapshots b ON b.preview_id=p.id
           JOIN preview_source_commits g ON g.preview_id=p.id
           LEFT JOIN project_sessions m ON m.session_id=p.session_id
           WHERE p.id=?1 AND p.session_id=?2 AND m.project_id IS ?3
             AND g.commit_id=?4 AND b.manifest_sha256=?5)",
        params![
            preview_id,
            source_session_id,
            source_project_id,
            source_commit_id,
            manifest_sha256
        ],
        |r| r.get(0),
    )?;
    if !matches {
        return Err(invalid_start());
    }
    let (identity, bytes, digest): (String, Vec<u8>, String) = conn
        .query_row(
        "SELECT b.cad_identity,a.content,a.sha256 FROM preview_snapshots b
         JOIN snapshot_artifacts a USING(preview_id) WHERE b.preview_id=?1 AND a.name='manifest.json'",
        [preview_id],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )
    .optional()?
    .ok_or_else(unavailable)?;
    if &digest != manifest_sha256 || hash(&bytes) != digest {
        return Err(unavailable());
    }
    let manifest: Value = serde_json::from_slice(&bytes).map_err(|_| unavailable())?;
    if manifest["identity"]
        != serde_json::from_str::<Value>(&identity).map_err(|_| unavailable())?
    {
        return Err(unavailable());
    }
    let files = manifest["artifacts"].as_object().ok_or_else(unavailable)?;
    let mut statement = conn.prepare(
        "SELECT name,content,sha256 FROM snapshot_artifacts
           WHERE preview_id=?1 AND name!='manifest.json' AND name NOT GLOB 'source/*'
         UNION ALL SELECT 'model.stl',stl,sha256 FROM previews WHERE id=?1",
    )?;
    let mut rows = statement.query([preview_id])?;
    let mut count = 0;
    while let Some(row) = rows.next()? {
        let name: String = row.get(0)?;
        let content: Vec<u8> = row.get(1)?;
        let sha: String = row.get(2)?;
        let entry = files.get(&name).ok_or_else(unavailable)?;
        if entry["sha256"] != sha {
            return Err(unavailable());
        }
        verify_file(&content, entry, &name).map_err(|_| unavailable())?;
        count += 1;
    }
    if count != files.len() {
        return Err(unavailable());
    }
    // Existing verifier checks the local pin, parent, Git tree and source inventory.
    let (commit, tree) = verified_tree(store.root(), conn, preview_id)?.ok_or_else(unavailable)?;
    if &commit != source_commit_id {
        return Err(unavailable());
    }
    Ok(Some(tree))
}

// Reuse the exact source of one native project. The new session has its own
// model UID and Git root. Never use a foreign preview as an editable base.
fn copy_source(store: &Store, db: &Connection, pid: &str, start: &Start) -> Result<Vec<u8>> {
    let Start::Archive {
        source_project_id: Some(project),
        preview_id,
        ..
    } = start
    else {
        return Err(invalid_start());
    };
    if project != pid {
        return Err(invalid_start());
    }
    let native: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM preview_snapshots s JOIN projects p ON p.project_id=?2
          JOIN snapshot_artifacts f ON f.preview_id=s.preview_id AND f.name='model.FCStd'
          WHERE s.preview_id=?1 AND json_extract(s.cad_identity,'$.version')=?3
            AND json_extract(p.start,'$.kind')='blank')",
        params![preview_id, pid, crate::source_project::NATIVE_VERSION],
        |r| r.get(0),
    )?;
    if !native {
        return Err(invalid_start());
    }
    let mut tree = verify_start(store, db, start)?.ok_or_else(invalid_start)?;
    let code = tree
        .files
        .remove("source/model.py")
        .ok_or_else(unavailable)?;
    if tree.files.keys().any(|file| file.ends_with(".py"))
        || code.is_empty()
        || code.len() > crate::source_project::ManagedRoot::MAX_FILE_BYTES
    {
        return Err(invalid_start());
    }
    Ok(code)
}

// Only an explicitly selected source has this receipt. Resolve it again in
// the message transaction, before consuming the one-shot file version.
pub(crate) fn prepare_copy(
    store: &Store,
    db: &Connection,
    sid: &str,
    requested: Option<&FileReceipt>,
) -> Result<()> {
    let pending = db
        .query_row(
            "SELECT m.project_id, c.binding, c.file FROM session_source_starts c
         JOIN project_sessions m USING(session_id) JOIN sessions s ON s.id=c.session_id
         WHERE c.session_id=?1 AND s.input_revision=0",
            [sid],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                ))
            },
        )
        .optional()?;
    let Some((pid, binding, file)) = pending else {
        return Ok(());
    };
    let receipt: FileReceipt = serde_json::from_str(&file)?;
    if requested != Some(&receipt) {
        return Err(Error::new(
            409,
            "source_start_required",
            "请先按选定的源码版本构建独立首版。",
        ));
    }
    let data = copy_source(store, db, &pid, &serde_json::from_str(&binding)?)?;
    receipt.stage_copy(db, sid, &data)
}

fn project(conn: &Connection, pid: &str) -> Result<Value> {
    conn.query_row(
        "SELECT sequence,name,default_session_id,start,created_at FROM projects WHERE project_id=?1",
        [pid],
        |r| Ok(json!({
            "project_id": pid,
            "sequence": r.get::<_, i64>(0)?,
            "name": r.get::<_, String>(1)?,
            "default_session_id": r.get::<_, String>(2)?,
            "start": crate::store::parse(r.get(3)?)?,
            "created_at": r.get::<_, String>(4)?,
        })),
    )
    .optional()?
    .ok_or_else(Error::missing)
}

// A data-only origin has an immutable STEP or FCStd artifact and no program source.
// Check the immutable initial preview, not a mutable current pointer.
// Ordinary source-backed producers may also export STEP.
fn frozen_origin(conn: &Connection, sid: &str) -> Result<Option<Value>> {
    let origin = conn
        .query_row(
            "SELECT p.id,a.sha256,length(a.content),b.manifest_sha256,a.name
             FROM previews p
             JOIN preview_snapshots b ON b.preview_id=p.id
             JOIN snapshot_artifacts a ON a.preview_id=p.id AND a.name IN ('origin.step','origin.FCStd')
             WHERE p.session_id=?1 AND p.base_preview_id IS NULL AND p.source_python=''",
            [sid],
            |r| {
                Ok(json!({
                    "kind": if r.get::<_, String>(4)? == "origin.FCStd" { "frozen_fcstd" } else { "frozen_step" },
                    "read_only": true,
                    "preview_id": r.get::<_, String>(0)?,
                    "sha256": r.get::<_, String>(1)?,
                    "byte_length": r.get::<_, i64>(2)?,
                    "manifest_sha256": r.get::<_, String>(3)?,
                }))
            },
        )
        .optional()?;
    Ok(origin)
}

fn member(conn: &Connection, pid: &str, sid: &str) -> Result<Value> {
    let mut row = conn.query_row(
        "SELECT m.sequence,COALESCE(m.name,'会话 ' || (
            SELECT count(*) FROM project_sessions n WHERE n.project_id=m.project_id AND n.sequence<=m.sequence
         )),a.created_at,a.last_active_at
         FROM project_sessions m JOIN session_activity a ON a.session_id=m.session_id
         WHERE m.project_id=?1 AND m.session_id=?2",
        params![pid, sid],
        |r| Ok(json!({
            "project_id": pid,
            "session_id": sid,
            "sequence": r.get::<_, i64>(0)?,
            "name": r.get::<_, String>(1)?,
            "created_at": r.get::<_, String>(2)?,
            "last_active_at": r.get::<_, String>(3)?,
        })),
    )
    .optional()?
    .ok_or_else(Error::missing)?;
    if let Some(status) = crate::step_import::status(conn, sid)? {
        row["step_import"] = status;
    }
    if let Some(origin) = frozen_origin(conn, sid)? {
        row["origin"] = origin;
    }
    if let Some(source) = conn.query_row(
        "SELECT binding,file FROM session_source_starts WHERE session_id=?1", [sid],
        |r| Ok(json!({"binding":crate::store::parse(r.get(0)?)?, "file":crate::store::parse(r.get(1)?)?}))
    ).optional()? {
        row["source_copy"] = source;
    }
    Ok(row)
}

fn prior(
    conn: &Connection,
    submission: &str,
    name: Option<&str>,
) -> Result<Option<(String, String)>> {
    let previous = conn
        .query_row(
            "SELECT project_id,session_id,name IS ?2 FROM project_sessions WHERE submission_id=?1",
            params![submission, name],
            |r| Ok((r.get(0)?, r.get(1)?, r.get::<_, bool>(2)?)),
        )
        .optional()?;
    match previous {
        Some((pid, sid, true)) => Ok(Some((pid, sid))),
        Some(_) => Err(conflict()),
        None => Ok(None),
    }
}

fn link(
    conn: &Connection,
    pid: &str,
    sid: &str,
    name: Option<&str>,
    submission: &str,
) -> Result<()> {
    conn.execute(
        "INSERT INTO project_sessions(project_id,session_id,name,submission_id)
                  VALUES (?1,?2,?3,?4)",
        params![pid, sid, name, submission],
    )?;
    Ok(())
}

fn create(store: &Store, input: CreateProject) -> Result<(StatusCode, Json<Value>)> {
    let name = input.name.as_deref().unwrap_or("新项目").trim();
    let session_name = input.session_name.as_deref().map(str::trim);
    validate(&input.submission_id, name)?;
    if let Some(value) = session_name {
        validate(&input.submission_id, value)?;
    }
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let start = serde_json::to_value(&input.start)?;
    if let Some((pid, sid)) = prior(&tx, &input.submission_id, session_name)? {
        let saved = project(&tx, &pid)?;
        if saved["default_session_id"] != sid || saved["name"] != name || saved["start"] != start {
            return Err(conflict());
        }
        return Ok((StatusCode::OK, Json(saved)));
    }
    verify_start(store, &tx, &input.start)?;
    let pid = Uuid::new_v4().to_string();
    let sid = insert_session(&tx)?;
    tx.execute(
        "INSERT INTO projects(project_id,name,default_session_id,start) VALUES (?1,?2,?3,?4)",
        params![pid, name, sid, start.to_string()],
    )?;
    link(&tx, &pid, &sid, session_name, &input.submission_id)?;
    let saved = project(&tx, &pid)?;
    tx.commit()?;
    Ok((StatusCode::CREATED, Json(saved)))
}

fn add(store: &Store, pid: &str, input: AddSession) -> Result<(StatusCode, Json<Value>)> {
    let name = input.name.as_deref().map(str::trim);
    validate(&input.submission_id, name.unwrap_or("会话"))?;
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let current = project(&tx, pid)?;
    if let Some((parent, sid)) = prior(&tx, &input.submission_id, name)? {
        if parent != pid || current["default_session_id"] == sid {
            return Err(conflict());
        }
        let saved = member(&tx, pid, &sid)?;
        if saved.get("origin").is_some()
            || saved.get("step_import").is_some()
            || saved["source_copy"]["binding"] != json!(input.source_start)
        {
            return Err(conflict());
        }
        return Ok((StatusCode::OK, Json(saved)));
    }
    let sid = insert_session(&tx)?;
    link(&tx, pid, &sid, name, &input.submission_id)?;
    if let Some(start) = input.source_start {
        let code = copy_source(store, &tx, pid, &start)?;
        let Start::Archive { preview_id, .. } = &start else {
            return Err(invalid_start());
        };
        let receipt = FileReceipt::source_copy(&sid, &code);
        tx.execute("INSERT INTO session_source_starts(session_id,preview_id,binding,file) VALUES(?1,?2,?3,?4)",
            params![sid, preview_id, serde_json::to_string(&start)?, serde_json::to_string(&receipt)?])?;
    }
    let saved = member(&tx, pid, &sid)?;
    tx.commit()?;
    Ok((StatusCode::CREATED, Json(saved)))
}

pub(crate) fn reserve_step(
    conn: &Connection,
    pid: &str,
    submission: &str,
    digest: &str,
) -> Result<(String, bool)> {
    let name = "STEP 只读评审";
    validate(submission, name)?;
    project(conn, pid)?;
    if let Some((owner, sid)) = prior(conn, submission, Some(name))? {
        if owner != pid
            || crate::step_import::status(conn, &sid)?.is_none_or(|row| row["sha256"] != digest)
        {
            return Err(conflict());
        }
        return Ok((sid, false));
    }
    let sid = insert_session(conn)?;
    link(conn, pid, &sid, Some(name), submission)?;
    Ok((sid, true))
}

impl Store {
    /// Local producer boundary, never a route accepting caller-made geometry.
    /// The trusted producer must check the staged bytes with OCCT before calling.
    /// No target session is accepted. Project membership, attempt, assets and
    /// the origin become visible in the same transaction.
    pub fn import_step_session(
        &self,
        project_id: &str,
        submission: &str,
        name: &str,
        staged: crate::snapshot::StagedStep<'_>,
        input: crate::contract::SnapshotInput,
    ) -> Result<Value> {
        let name = name.trim();
        validate(submission, name)?;
        let snapshot = crate::snapshot::validate_step(input, staged)?;
        let mut conn = self.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        project(&tx, project_id)?;
        if let Some((owner, sid)) = prior(&tx, submission, Some(name))? {
            if owner != project_id {
                return Err(conflict());
            }
            let saved = member(&tx, project_id, &sid)?;
            if saved.get("step_import").is_some()
                || saved["origin"]["kind"] != "frozen_step"
                || saved["origin"]["sha256"] != snapshot.manifest["source"]["sha256"]
            {
                return Err(conflict());
            }
            return Ok(saved);
        }
        let sid = insert_session(&tx)?;
        link(&tx, project_id, &sid, Some(name), submission)?;
        let aid = self.start_step_in(&tx, &sid)?;
        self.archive_step_in(&tx, &aid, &snapshot)?;
        let saved = member(&tx, project_id, &sid)?;
        tx.commit()?;
        Ok(saved)
    }
}

// Managed slots stay alive while the supervisor drains Docker/CAD resources,
// even after the SQL attempt is terminal. Mirror only their lifetime, without
// acquiring the async supervisor mutex from inside the database transaction.
#[derive(Clone, Default)]
pub(crate) struct ManagedWriters(Arc<std::sync::Mutex<std::collections::BTreeMap<String, usize>>>);

pub(crate) struct ManagedSlot(ManagedWriters, String);

impl ManagedWriters {
    pub(crate) fn hold(&self, sid: &str) -> ManagedSlot {
        let mut slots = self.0.lock().unwrap_or_else(|e| e.into_inner());
        *slots.entry(sid.to_owned()).or_default() += 1;
        ManagedSlot(self.clone(), sid.to_owned())
    }

    fn active(&self, conn: &Connection, pid: &str) -> Result<Option<String>> {
        let slots = self
            .0
            .lock()
            .map_err(|_| Error::internal("Managed session lock poisoned"))?;
        if !slots.is_empty() {
            let mut query = conn.prepare(
                "SELECT EXISTS(SELECT 1 FROM project_sessions WHERE project_id=?1 AND session_id=?2)"
            )?;
            for sid in slots.keys() {
                if query.query_row(params![pid, sid], |r| r.get::<_, bool>(0))? {
                    return Ok(Some(sid.clone()));
                }
            }
        }
        Ok(None)
    }
}

impl Drop for ManagedSlot {
    fn drop(&mut self) {
        let Self(registry, sid) = self;
        let mut slots = registry.0.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(n) = slots.get_mut(sid) {
            *n -= 1;
            if *n == 0 {
                slots.remove(sid);
            }
        }
    }
}

// A terminal worker is still the owner until settlement. A stopped managed
// attempt likewise holds admission until its explicit cleanup receipt.
fn writer(store: &Store, conn: &Connection, pid: &str) -> Result<Option<String>> {
    if let Some(sid) = store.managed_writers.active(conn, pid)? {
        return Ok(Some(sid));
    }
    Ok(conn.query_row(
        "SELECT s.id FROM project_sessions m JOIN sessions s ON s.id=m.session_id
         WHERE m.project_id=?1 AND (
             s.state='running'
             OR EXISTS (SELECT 1 FROM attempts a JOIN remote_worker_jobs j ON j.attempt_id=a.id
                        WHERE a.session_id=s.id AND j.state IN ('queued','claimed'))
             OR EXISTS (SELECT 1 FROM events e WHERE e.session_id=s.id AND e.kind='attempt_stop_requested'
                        AND NOT EXISTS (SELECT 1 FROM events c WHERE c.session_id=s.id
                          AND c.attempt_id=e.attempt_id AND c.id>e.id AND c.kind='attempt_stop_cleanup'
                          AND json_extract(c.payload,'$.status')='cleaned'))
         ) LIMIT 1",
        [pid],
        |r| r.get(0),
    ).optional()?)
}

pub(crate) fn pending_worker(conn: &Connection, sid: &str) -> Result<bool> {
    Ok(conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM remote_worker_jobs j JOIN attempts a ON a.id=j.attempt_id
         WHERE a.session_id=?1 AND j.state IN ('queued','claimed'))",
        [sid],
        |row| row.get(0),
    )?)
}

pub(crate) fn admit_writer(
    store: &Store,
    conn: &Connection,
    sid: &str,
    replacement: bool,
) -> Result<()> {
    admit_attempt(store, conn, sid, replacement, false)
}

pub(crate) fn admit_attempt(
    store: &Store,
    conn: &Connection,
    sid: &str,
    replacement: bool,
    box_copy: bool,
) -> Result<()> {
    let origin = frozen_origin(conn, sid)?;
    let imported = origin.as_ref().is_some_and(|o| o["kind"] == "frozen_fcstd");
    if imported != box_copy {
        return Err(Error::new(
            409,
            "frozen_fcstd",
            "导入的 FCStd 为只读基线，不支持源码修改。",
        ));
    }
    if (origin.is_some() && !box_copy) || crate::step_import::status(conn, sid)?.is_some() {
        return Err(Error::new(
            409,
            "frozen_step",
            "Imported STEP geometry is read-only",
        ));
    }
    let pid: Option<String> = conn
        .query_row(
            "SELECT project_id FROM project_sessions WHERE session_id=?1",
            [sid],
            |row| row.get(0),
        )
        .optional()?;
    if let Some(pid) = pid
        && let Some(active) = writer(store, conn, &pid)?
        && !(replacement && active == sid && !pending_worker(conn, sid)?)
    {
        let mut error = Error::new(
            409,
            "project_busy",
            "Another write is active in this project. Refresh before retrying.",
        );
        error.active_session_id = Some(active);
        return Err(error);
    }
    Ok(())
}

fn directory(store: &Store, pid: Option<&str>, before: Option<i64>, limit: usize) -> Result<Value> {
    if before.is_some_and(|n| n <= 0) {
        return Err(Error::invalid("Use a positive before cursor"));
    }
    let mut conn = store.connection()?;
    let tx = conn.transaction()?;
    let sql = if pid.is_some() {
        "SELECT session_id FROM project_sessions WHERE project_id=?1 AND sequence<?2 ORDER BY sequence DESC LIMIT ?3"
    } else {
        "SELECT project_id FROM projects WHERE ?1 IS NULL AND sequence<?2 ORDER BY sequence DESC LIMIT ?3"
    };
    let mut stmt = tx.prepare(sql)?;
    let ids = stmt
        .query_map(params![pid, before.unwrap_or(i64::MAX), limit + 1], |r| {
            r.get::<_, String>(0)
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let items = ids
        .iter()
        .take(limit)
        .map(|id| match pid {
            Some(pid) => member(&tx, pid, id),
            None => project(&tx, id),
        })
        .collect::<Result<Vec<_>>>()?;
    let next = if ids.len() > limit {
        items.last().and_then(|v| v["sequence"].as_i64())
    } else {
        None
    };
    let mut page = json!({"items":items,"next_before":next});
    if let Some(pid) = pid {
        page["project_id"] = json!(pid);
        page["default_session_id"] = project(&tx, pid)?["default_session_id"].clone();
        page["active_session_id"] = json!(writer(store, &tx, pid)?);
    }
    Ok(page)
}

// Older rows lack a project and creation time. Page by their durable ID,
// never by rowid, and expose no workspace, checkpoint or message content.
async fn list_unassigned(
    State(s): State<Arc<Store>>,
    query: PageQuery<String>,
) -> Result<Json<Value>> {
    let (before, limit) = pagination(query)?;
    if let Some(cursor) = &before {
        text(cursor, "before", 128)?;
    }
    let result = run(s, move |s| {
        let conn = s.connection()?;
        let mut stmt = conn.prepare(
            "SELECT s.id,a.created_at,a.last_active_at FROM sessions s
             LEFT JOIN project_sessions m ON m.session_id=s.id
             LEFT JOIN session_activity a ON a.session_id=s.id
             WHERE m.session_id IS NULL AND (?1 IS NULL OR s.id<?1)
             ORDER BY s.id DESC LIMIT ?2",
        )?;
        let mut items = stmt
            .query_map(params![before, limit + 1], |r| {
                let id = r.get::<_, String>(0)?;
                Ok(json!({
                    "name": format!("未归属会话 · {:.8}", id),
                    "session_id": id,
                    "created_at": r.get::<_, Option<String>>(1)?,
                    "last_active_at": r.get::<_, Option<String>>(2)?,
                }))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let next = if items.len() > limit {
            items.pop();
            items.last().map(|row| row["session_id"].clone())
        } else {
            None
        };
        Ok(json!({"items":items,"next_before":next}))
    })
    .await?;
    Ok(Json(result))
}

async fn create_project(
    State(s): State<Arc<Store>>,
    Body(input): Body<CreateProject>,
) -> Result<impl IntoResponse> {
    run(s, move |s| create(s, input)).await
}
async fn add_session(
    State(s): State<Arc<Store>>,
    Path(pid): Path<String>,
    provider: Option<axum::Extension<crate::provider::Provider>>,
    headers: axum::http::HeaderMap,
    Body(input): Body<AddSession>,
) -> Result<impl IntoResponse> {
    if input.source_start.is_some() {
        crate::provider::Provider::authorize_workbench(provider.as_ref().map(|p| &p.0), &headers)?;
    }
    run(s, move |s| add(s, &pid, input)).await
}
async fn list_projects(State(s): State<Arc<Store>>, query: PageQuery) -> Result<Json<Value>> {
    let (before, limit) = pagination(query)?;
    Ok(Json(
        run(s, move |s| directory(s, None, before, limit)).await?,
    ))
}
async fn list_sessions(
    State(s): State<Arc<Store>>,
    Path(pid): Path<String>,
    query: PageQuery,
) -> Result<Json<Value>> {
    let (before, limit) = pagination(query)?;
    Ok(Json(
        run(s, move |s| directory(s, Some(&pid), before, limit)).await?,
    ))
}
async fn read_project(State(s): State<Arc<Store>>, Path(pid): Path<String>) -> Result<Json<Value>> {
    Ok(Json(
        run(s, move |s| project(&*s.connection()?, &pid)).await?,
    ))
}
async fn read_member(
    State(s): State<Arc<Store>>,
    Path((pid, sid)): Path<(String, String)>,
) -> Result<Json<Value>> {
    Ok(Json(
        run(s, move |s| member(&*s.connection()?, &pid, &sid)).await?,
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contract::StartAttempt;

    fn pair(store: &Store) -> (String, String) {
        let (_, Json(project)) = create(
            store,
            CreateProject {
                submission_id: Uuid::new_v4().to_string(),
                name: None,
                session_name: None,
                start: Start::Blank {},
            },
        )
        .unwrap();
        let (_, Json(child)) = add(
            store,
            project["project_id"].as_str().unwrap(),
            AddSession {
                source_start: None,
                submission_id: Uuid::new_v4().to_string(),
                name: None,
            },
        )
        .unwrap();
        (
            project["default_session_id"].as_str().unwrap().to_owned(),
            child["session_id"].as_str().unwrap().to_owned(),
        )
    }

    fn begin(store: &Store, sid: &str) -> Result<Value> {
        store.start_attempt(
            sid,
            StartAttempt {
                expected_input_revision: 0,
                base_preview_id: None,
                goal: "fixture".into(),
            },
        )
    }

    fn denied(store: &Store, idle: &str, owner: &str) {
        let err = begin(store, idle).unwrap_err();
        assert_eq!(err.code, "project_busy");
        assert_eq!(err.active_session_id.as_deref(), Some(owner));
        assert!(!store.root().join("workspaces").join(idle).exists());
    }

    #[test]
    fn two_connections_share_a_single_winner() {
        let dir = tempfile::tempdir().unwrap();
        let a = Store::open(dir.path().into()).unwrap();
        let b = Store::open(dir.path().into()).unwrap();
        let (first, second) = pair(&a);
        let gate = std::sync::Barrier::new(2);
        let start = |store: &Store, sid: &str| {
            gate.wait();
            begin(store, sid)
        };
        std::thread::scope(|scope| {
            let t = scope.spawn(|| start(&a, &first));
            let other = start(&b, &second);
            let (winner, err) = match (t.join().unwrap(), other) {
                (Ok(v), Err(e)) | (Err(e), Ok(v)) => (v, e),
                pair => panic!("Expected one winner, got {pair:?}"),
            };
            assert_eq!(err.code, "project_busy");
            assert_eq!(
                err.active_session_id.as_deref(),
                winner["session_id"].as_str()
            );
        });
        let n: i64 = a
            .connection()
            .unwrap()
            .query_row("SELECT count(*) FROM attempts", [], |r| r.get(0))
            .unwrap();
        assert_eq!(n, 1);
    }

    #[test]
    fn terminal_worker_waits_for_settlement_across_reopen() {
        let dir = tempfile::tempdir().unwrap();
        let store = Store::open(dir.path().into()).unwrap();
        let (owner, idle) = pair(&store);
        let running = begin(&store, &owner).unwrap();
        let aid = running["id"].as_str().unwrap();
        store.connection().unwrap().execute(
            "INSERT INTO remote_worker_jobs(attempt_id,kind,state,worker_id,step_sha256,step_size) VALUES (?1,'frozen_step','claimed','fixture',hex(zeroblob(32)),1)",
            [aid],
        ).unwrap();
        assert!(admit_writer(&store, &store.connection().unwrap(), &owner, true).is_err());
        crate::store::finish_attempt(&store.connection().unwrap(), aid, &owner, "failed").unwrap();
        drop(store);
        let store = Store::open(dir.path().into()).unwrap();
        denied(&store, &idle, &owner);
        store
            .connection()
            .unwrap()
            .execute(
                "UPDATE remote_worker_jobs SET state='settled' WHERE attempt_id=?1",
                [aid],
            )
            .unwrap();
        begin(&store, &idle).unwrap();
    }

    #[test]
    fn cleanup_receipt_and_managed_slot_must_both_clear() {
        let dir = tempfile::tempdir().unwrap();
        let store = Store::open(dir.path().into()).unwrap();
        let (owner, idle) = pair(&store);
        let running = begin(&store, &owner).unwrap();
        let aid = running["id"].as_str().unwrap();
        store.request_stop(&owner, aid, 1).unwrap();
        denied(&store, &idle, &owner);
        store.record_stop_cleanup(aid, "blocked").unwrap();
        drop(store);
        let store = Store::open(dir.path().into()).unwrap();
        denied(&store, &idle, &owner);
        let slot = store.managed_writers.hold(&owner);
        store.record_stop_cleanup(aid, "cleaned").unwrap();
        denied(&store, &idle, &owner);
        drop(slot);
        begin(&store, &idle).unwrap();
    }
}
