//! Single-use conversation files. Staging or sending bytes never starts CAD.
//! Only an explicit authorized action may build a FreeCAD .py or inspect a saved FCStd.
use crate::{
    api::{no_store, run},
    conversation::{FileAction, session_exists},
    provider::Provider,
    snapshot::hash,
    source_project::{ENTRYPOINT, ManagedRoot, SourceEngine},
    step_import::bounded_step_bytes,
    store::{Error, Result, Store},
};
use axum::{
    Extension, Json, Router,
    extract::{Path, Request, State},
    http::{StatusCode, header},
    middleware,
    response::IntoResponse,
    routing::{get, put},
};
use base64::{Engine, engine::general_purpose::STANDARD};
use rusqlite::{Connection, OptionalExtension, Row, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::sync::Arc;
use uuid::Uuid;

const V18_FILE_BYTES: usize = 512 * 1024;
const FILE_BYTES: usize = 1024 * 1024;
const PYTHON: &str = "text/x-python";
const FCSTD: &str = "application/x-extension-fcstd";
const PENDING_FILES: usize = 16;
const PENDING_BYTES: usize = 8 * 1024 * 1024;

// SQLite cannot widen a CHECK in place. The caller owns the same IMMEDIATE
// transaction for the DDL, copy, validation, user_version and remaining startup.
pub(crate) fn migrate_v18(tx: &rusqlite::Transaction<'_>, schema: &str) -> Result<()> {
    fn definitions(conn: &Connection) -> rusqlite::Result<Vec<String>> {
        conn.prepare(
            "SELECT sql FROM sqlite_schema WHERE tbl_name='conversation_files'
             AND sql IS NOT NULL ORDER BY type,name",
        )?
        .query_map([], |r| r.get(0))?
        .collect()
    }
    // v18 has no inbound references. RENAME would retarget a custom view,
    // trigger or foreign key to the temporary table and break it on DROP.
    if tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE tbl_name <> 'conversation_files'
         AND instr(lower(sql),'conversation_files') > 0)",
        [],
        |row| row.get::<_, bool>(0),
    )? {
        return Err(Error::internal(
            "Unexpected v18 conversation file dependency",
        ));
    }
    let original = definitions(tx)?;
    tx.execute_batch(
        "DROP INDEX pending_conversation_files;
         DROP TRIGGER freeze_conversation_file;
         DROP TRIGGER keep_conversation_file;
         ALTER TABLE conversation_files RENAME TO previous_conversation_files;",
    )?;
    tx.execute_batch(schema)?;
    // Only the size CHECK may differ. Refuse an unknown schema rather than
    // silently discarding other columns, constraints, indexes or triggers.
    let current_limit = format!("BETWEEN 1 AND {FILE_BYTES}");
    let previous_limit = format!("BETWEEN 1 AND {V18_FILE_BYTES}");
    let expected: Vec<_> = definitions(tx)?
        .iter()
        .map(|sql| sql.replace(&current_limit, &previous_limit))
        .collect();
    if original != expected {
        return Err(Error::internal("Unexpected v18 conversation file schema"));
    }
    tx.execute_batch(
        "INSERT INTO conversation_files(rowid,session_id,file_id,version,sha256,byte_length,content,expires_at,submission_id)
         SELECT rowid,session_id,file_id,version,sha256,byte_length,content,expires_at,submission_id
         FROM previous_conversation_files;",
    )?;
    // Check one stored version at a time, including expired and already sent bytes.
    // A cancellation before PUT has no metadata. Later cancellations keep it.
    let mut stmt = tx.prepare(
        "SELECT file_id,version,sha256,byte_length,content,expires_at,submission_id
         FROM conversation_files",
    )?;
    let mut rows = stmt.query([])?;
    while let Some(row) = rows.next()? {
        let digest: Option<String> = row.get(2)?;
        let size: Option<usize> = row.get(3)?;
        let content: Option<Vec<u8>> = row.get(4)?;
        let _: i64 = row.get(5)?;
        let submission: Option<String> = row.get(6)?;
        let valid = match (digest, size, content) {
            (None, None, None) => true,
            (Some(sha), Some(n @ 1..=V18_FILE_BYTES), Some(bytes)) => {
                bytes.len() == n && hash(&bytes) == sha
            }
            (Some(sha), Some(1..=V18_FILE_BYTES), None) => {
                sha.len() == 64
                    && sha
                        .bytes()
                        .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
            }
            _ => false,
        };
        if !valid
            || check_id(&row.get::<_, String>(0)?).is_err()
            || check_id(&row.get::<_, String>(1)?).is_err()
            || submission.is_some_and(|id| Uuid::parse_str(&id).is_err())
        {
            return Err(Error::internal("Invalid v18 conversation file receipt"));
        }
    }
    tx.execute_batch("DROP TABLE previous_conversation_files;")?;
    let over_quota: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM conversation_files
         WHERE submission_id IS NULL AND content IS NOT NULL
         GROUP BY session_id HAVING count(*) > ?1 OR sum(byte_length) > ?2)",
        params![PENDING_FILES, PENDING_BYTES],
        |r| r.get(0),
    )?;
    if over_quota || tx.prepare("PRAGMA foreign_key_check")?.exists([])? {
        return Err(Error::internal(
            "Invalid file quota or foreign key during v18 migration",
        ));
    }
    Ok(())
}

pub(crate) fn routes() -> Router<Arc<Store>> {
    Router::new()
        .route(
            "/v1/sessions/{sid}/message-files/{fid}",
            put(stage).delete(cancel),
        )
        .route(
            "/v1/sessions/{sid}/messages/{mid}/files/{fid}",
            get(download),
        )
        .route_layer(middleware::from_fn(no_store))
}

#[derive(Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct FileReceipt {
    session_id: String,
    file_id: String,
    version: String,
    sha256: String,
    byte_length: usize,
    media_type: String,
    // Omit on legacy receipts so their original message request hashes still replay.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    display_name: Option<String>,
}

fn receipt(row: &Row<'_>) -> rusqlite::Result<FileReceipt> {
    // Each typed upload has a disjoint, immutable filename namespace.
    let display_name: Option<String> = row.get(5)?;
    Ok(FileReceipt {
        session_id: row.get(0)?,
        file_id: row.get(1)?,
        version: row.get(2)?,
        sha256: row.get(3)?,
        byte_length: row.get(4)?,
        media_type: match display_name.as_deref() {
            Some(name) if name.to_ascii_lowercase().ends_with(".py") => PYTHON,
            Some(name) if name.to_ascii_lowercase().ends_with(".fcstd") => FCSTD,
            _ => "model/step",
        }
        .into(),
        display_name,
    })
}

fn check_id(fid: &str) -> Result<()> {
    if !Uuid::parse_str(fid).is_ok_and(|v| v.to_string() == fid) {
        return Err(Error::invalid("Use a fresh canonical file UUID"));
    }
    Ok(())
}

// Optional metadata only. Unsafe or unrepresentable names use the old digest label.
fn display_name(req: &Request, media: &str) -> Option<String> {
    let mut headers = req.headers().get_all("x-file-name-base64").iter();
    let encoded = headers.next()?.as_bytes();
    // 255 UTF-8 bytes encode to exactly 340 Base64 characters.
    if encoded.len() > 340 || headers.next().is_some() {
        return None;
    }
    let name = String::from_utf8(STANDARD.decode(encoded).ok()?).ok()?;
    let (stem, ext) = name.rsplit_once('.')?;
    if stem.trim_matches([' ', '.']).is_empty()
        || !match media {
            PYTHON => ext.eq_ignore_ascii_case("py"),
            FCSTD => ext.eq_ignore_ascii_case("fcstd"),
            _ => ext.eq_ignore_ascii_case("step") || ext.eq_ignore_ascii_case("stp"),
        }
        || name.contains(['/', '\\', ':', '<', '>', '"', '|', '?', '*'])
        || name.chars().any(|c| {
            c.is_control() || matches!(c, '\u{061c}' | '\u{200e}'..='\u{200f}' | '\u{2028}'..='\u{202e}' | '\u{2066}'..='\u{2069}')
        })
    {
        return None;
    }
    Some(name)
}

// A copy receipt is materialized inside its authorized message transaction.
// Ordinary draft uploads and cancellations must never claim its reserved ID.
fn check_upload_id(db: &Connection, sid: &str, fid: &str) -> Result<()> {
    session_exists(db, sid)?;
    if db.query_row(
        "SELECT EXISTS(SELECT 1 FROM session_source_starts
         WHERE session_id=?1 AND json_extract(file,'$.file_id')=?2)",
        params![sid, fid],
        |r| r.get::<_, bool>(0),
    )? {
        return Err(Error::new(
            409,
            "source_file_reserved",
            "该文件标识已绑定会话起点。",
        ));
    }
    Ok(())
}

async fn stage(
    State(store): State<Arc<Store>>,
    Path((sid, fid)): Path<(String, String)>,
    provider: Option<Extension<Provider>>,
    req: Request,
) -> Result<(StatusCode, Json<FileReceipt>)> {
    check_id(&fid)?;
    let media = match req
        .headers()
        .get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
    {
        Some(PYTHON) => PYTHON,
        Some(FCSTD) => FCSTD,
        _ => "model/step",
    };
    let name = display_name(&req, media);
    if media != "model/step" {
        Provider::authorize_workbench(provider.as_ref().map(|p| &p.0), req.headers())?;
        if name.is_none()
            || req.headers().contains_key(header::CONTENT_ENCODING)
            || req.headers().get_all(header::CONTENT_TYPE).iter().count() != 1
        {
            return Err(Error::invalid(
                "请选择文件名有效的单个 .py 或 FCStd 原文件。",
            ));
        }
    }
    let expected = req
        .headers()
        .get("x-content-sha256")
        .cloned()
        .ok_or_else(|| Error::invalid("Supply X-Content-SHA256 for the selected file"))?;
    let data = if media != "model/step" {
        let limit = if media == FCSTD {
            FILE_BYTES
        } else {
            ManagedRoot::MAX_FILE_BYTES
        };
        tokio::time::timeout(
            std::time::Duration::from_secs(15),
            axum::body::to_bytes(req.into_body(), limit),
        )
        .await
        .map_err(|_| Error::new(408, "file_timeout", "附件上传超时。"))?
        .map_err(|_| {
            if media == FCSTD {
                Error::new(413, "file_too_large", "FCStd 文件不能超过 1 MiB。")
            } else {
                Error::new(413, "source_too_large", "FreeCAD 源文件不能超过 64 KiB。")
            }
        })?
    } else {
        bounded_step_bytes(req, FILE_BYTES).await?
    };
    let digest = hash(&data);
    if data.is_empty() || expected.as_bytes() != digest.as_bytes() {
        return Err(Error::invalid(
            "Expected nonempty bytes matching X-Content-SHA256",
        ));
    }
    run(store, move |s| {
        let mut conn = s.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        check_upload_id(&tx, &sid, &fid)?;
        tx.execute(
            "UPDATE conversation_files SET content=NULL WHERE session_id=?1 AND submission_id IS NULL
             AND content IS NOT NULL AND expires_at<=unixepoch()",
            [&sid],
        )?;
        let prior = tx
            .query_row(
                "SELECT session_id,file_id,version,sha256,byte_length,display_name,content IS NULL
            FROM conversation_files WHERE session_id=?1 AND file_id=?2",
                params![sid, fid],
                |row| {
                    if row.get::<_, bool>(6)? {
                        Ok(None)
                    } else {
                        receipt(row).map(Some)
                    }
                },
            )
            .optional()?;
        if let Some(prior) = prior {
            let Some(saved) = prior else {
                tx.commit()?;
                return Err(Error::new(410, "file_gone", "Use a new upload ID"));
            };
            if saved.sha256 != digest || saved.byte_length != data.len() || saved.media_type != media
                || (media == PYTHON && saved.display_name != name) {
                return Err(Error::new(
                    409,
                    "submission_conflict",
                    "File ID already used with different content or metadata",
                ));
            }
            tx.commit()?;
            return Ok((StatusCode::OK, Json(saved)));
        }
        // Expiry, replay, capacity and INSERT share this immediate writer transaction.
        let (pending, bytes): (usize, usize) = tx.query_row(
            "SELECT count(*), coalesce(sum(byte_length), 0) FROM conversation_files
             WHERE session_id=?1 AND submission_id IS NULL AND content IS NOT NULL",
            [&sid],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?;
        if pending >= PENDING_FILES || bytes.saturating_add(data.len()) > PENDING_BYTES {
            return Err(Error::new(
                409,
                "draft_files_full",
                "Cancel unused files before uploading more",
            ));
        }
        let saved = tx.query_row(
            "INSERT INTO conversation_files(session_id,file_id,version,sha256,byte_length,content,display_name)
            VALUES(?1,?2,?3,?4,?5,?6,?7) RETURNING session_id,file_id,version,sha256,byte_length,display_name",
            params![
                sid,
                fid,
                Uuid::new_v4().to_string(),
                digest,
                data.len(),
                data.as_ref(),
                name
            ],
            receipt,
        )?;
        tx.commit()?;
        Ok((StatusCode::CREATED, Json(saved)))
    })
    .await
}

async fn cancel(
    State(store): State<Arc<Store>>,
    Path((sid, fid)): Path<(String, String)>,
) -> Result<StatusCode> {
    check_id(&fid)?;
    run(store, move |s| {
        let mut conn = s.connection()?;
        let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
        check_upload_id(&tx, &sid, &fid)?;
        // Cancellation can win before the last upload chunk has arrived.
        tx.execute(
            "INSERT INTO conversation_files(session_id,file_id,version) VALUES(?1,?2,?3)
            ON CONFLICT(session_id,file_id) DO UPDATE SET content=NULL
            WHERE submission_id IS NULL AND content IS NOT NULL",
            params![sid, fid, Uuid::new_v4().to_string()],
        )?;
        if tx.query_row(
            "SELECT submission_id IS NOT NULL FROM conversation_files
            WHERE session_id=?1 AND file_id=?2",
            params![sid, fid],
            |r| r.get::<_, bool>(0),
        )? {
            return Err(Error::new(
                409,
                "file_sent",
                "Cannot remove a sent attachment",
            ));
        }
        tx.commit()?;
        Ok(StatusCode::NO_CONTENT)
    })
    .await
}

fn verified(data: Vec<u8>, file: &FileReceipt) -> Result<Vec<u8>> {
    if data.len() != file.byte_length || hash(&data) != file.sha256 {
        return Err(Error::internal("Conversation file integrity check failed"));
    }
    Ok(data)
}

// Called inside the immediate message transaction, only after checking submission replay.
pub(crate) fn bind(
    conn: &Connection,
    sid: &str,
    submission: &str,
    file: &FileReceipt,
) -> Result<Vec<u8>> {
    let invalid = || Error::reference("Select an unexpired, unsent file version from this session");
    let (saved, data) = conn
        .query_row(
            "UPDATE conversation_files SET submission_id=?3
         WHERE session_id=?1 AND file_id=?2 AND submission_id IS NULL
          AND content IS NOT NULL AND expires_at>unixepoch()
         RETURNING session_id,file_id,version,sha256,byte_length,display_name,content",
            params![sid, file.file_id, submission],
            |r| Ok((receipt(r)?, r.get(6)?)),
        )
        .optional()?
        .ok_or_else(invalid)?;
    if &saved != file {
        return Err(invalid());
    }
    verified(data, &saved)
}

pub(crate) enum BoundFile {
    Source(ManagedRoot),
    FrozenFcstd,
}

impl FileReceipt {
    pub(crate) fn source_copy(sid: &str, data: &[u8]) -> Self {
        Self {
            session_id: sid.to_owned(),
            file_id: Uuid::new_v4().to_string(),
            version: Uuid::new_v4().to_string(),
            sha256: hash(data),
            byte_length: data.len(),
            media_type: PYTHON.to_owned(),
            display_name: Some(ENTRYPOINT.to_owned()),
        }
    }

    pub(crate) fn stage_copy(&self, db: &Connection, sid: &str, data: &[u8]) -> Result<()> {
        if self.session_id != sid || self.sha256 != hash(data) || self.byte_length != data.len()
            || db.execute(
                "INSERT INTO conversation_files(session_id,file_id,version,sha256,byte_length,content,display_name)
                 VALUES (?1,?2,?3,?4,?5,?6,?7) ON CONFLICT(session_id,file_id) DO NOTHING",
                params![sid,self.file_id,self.version,self.sha256,data.len(),data,ENTRYPOINT],
            )? != 1 {
            return Err(Error::reference("选定来源与待构建的源码不符。"));
        }
        Ok(())
    }

    pub(crate) fn resolve(&self, action: &FileAction, data: Vec<u8>) -> Result<BoundFile> {
        match action {
            FileAction::ImportFcstd
                if self.media_type == FCSTD && data.starts_with(b"PK\x03\x04") =>
            {
                Ok(BoundFile::FrozenFcstd)
            }
            // bind() checked this exact receipt against the stored .py. Its
            // display name never becomes a filesystem path or a runner command.
            FileAction::BuildFreecad if self.media_type == PYTHON => {
                let invalid =
                    || Error::invalid("请选择 UTF-8 格式的 FreeCAD .py 源文件（最多 64 KiB）。");
                ManagedRoot::new(
                    SourceEngine::Freecad,
                    String::from_utf8(data).map_err(|_| invalid())?,
                )
                .map(BoundFile::Source)
                .ok_or_else(invalid)
            }
            _ => Err(Error::invalid(
                "文件类型与操作不符，请选择原生 FCStd 工程或 .py 源文件。",
            )),
        }
    }
}

// Only this authenticated message can supply the bytes. The job never takes
// a path, raw HTTP payload, model text or a mutable session selection.
pub(crate) fn frozen_fcstd(conn: &Connection, aid: &str) -> Result<Vec<u8>> {
    let (saved, data) = conn.query_row(
        "SELECT f.session_id,f.file_id,f.version,f.sha256,f.byte_length,f.display_name,f.content
         FROM conversation_source_inputs i JOIN conversation_messages m ON i.message_id=m.id
         JOIN conversation_files f ON m.session_id=f.session_id AND m.submission_id=f.submission_id
         JOIN attempts a ON a.id=i.attempt_id AND a.session_id=f.session_id
         WHERE a.id=?1 AND a.base_preview_id IS NULL
           AND json_extract(i.context,'$.expected_input_revision')+1=a.input_revision
           AND json_type(i.context,'$.base_preview_id')='null'
           AND json_type(i.context,'$.source_commit_id')='null'
           AND json_extract(i.outcome,'$.status')='accepted'
           AND json_extract(i.outcome,'$.decision')='fcstd_import'
           AND json_extract(i.outcome,'$.attempt_id')=a.id",
        [aid],
        |r| Ok((receipt(r)?, r.get(6)?)),
    )?;
    if saved.media_type != FCSTD {
        return Err(Error::missing());
    }
    verified(data, &saved)
}

pub(crate) fn decorate(conn: &Connection, mut message: Value) -> Result<Value> {
    let file = conn
        .query_row(
            "SELECT session_id,file_id,version,sha256,byte_length,display_name FROM conversation_files
         WHERE session_id=?1 AND submission_id=?2",
            params![
                message["session_id"].as_str(),
                message["submission_id"].as_str()
            ],
            receipt,
        )
        .optional()?;
    if let Some(file) = file {
        message["files"] = json!([file]);
    }
    Ok(message)
}

async fn download(
    State(store): State<Arc<Store>>,
    Path((sid, mid, fid)): Path<(String, i64, String)>,
) -> Result<impl IntoResponse> {
    let data = run(store, move |s| {
        let conn = s.connection()?;
        let (saved, data) = conn
            .query_row(
                "SELECT f.session_id,f.file_id,f.version,f.sha256,f.byte_length,f.display_name,f.content
             FROM conversation_files f JOIN conversation_messages m USING(session_id,submission_id)
             WHERE f.session_id=?1 AND m.id=?2 AND f.file_id=?3",
                params![sid, mid, fid],
                |r| Ok((receipt(r)?, r.get(6)?)),
            )
            .optional()?
            .ok_or_else(Error::missing)?;
        verified(data, &saved)
    })
    .await?;
    Ok((
        [
            (header::CONTENT_TYPE, "application/octet-stream"),
            (header::CONTENT_DISPOSITION, "attachment"),
            (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
        ],
        data,
    ))
}
