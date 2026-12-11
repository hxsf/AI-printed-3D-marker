//! Capture now, describe/export later. Core bytes never consult live history again.
use crate::{
    feedback, feedback_actions, feedback_archive, feedback_budget,
    feedback_content::{self, EvidenceRef},
    feedback_discard, feedback_materials, feedback_text,
    snapshot::hash,
    store::{Error, Result, Store, text},
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use uuid::Uuid;

const MAX_CAPTURE_BYTES: usize = 1024 * 1024;
const CORE_NAMES: [&str; 5] = [
    "actions.json",
    "events.json",
    "messages.json",
    "process.json",
    "version.json",
];
type File = (String, Vec<u8>, String);

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct CaptureInput {
    submission_id: String,
    event_id: i64,
    attempt_id: String,
    #[serde(default)]
    message_id: Option<i64>,
    #[serde(default)]
    preview_id: Option<String>,
    #[serde(default)]
    slice_id: Option<String>,
    // Keep pre-plate capture request hashes stable when this field is absent.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    plate_number: Option<u32>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ExportInput {
    submission_id: String,
    expected: String,
    actual: String,
    #[serde(default)]
    description: Option<String>,
    #[serde(default)]
    evidence: Vec<EvidenceRef>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    body: Option<feedback_text::Body>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    image_ids: Vec<String>,
}

fn normalized_uuid(value: &str) -> Result<String> {
    Uuid::parse_str(value)
        .map(|v| v.to_string())
        .map_err(|_| Error::invalid("Expected a UUID identifier"))
}

fn mismatch() -> Error {
    Error::new(
        409,
        "feedback_capture_mismatch",
        "Frozen feedback capture failed its integrity check",
    )
}

fn now(conn: &Connection) -> Result<String> {
    Ok(
        conn.query_row("SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')", [], |r| {
            r.get(0)
        })?,
    )
}

fn descriptors(files: &[File]) -> Vec<Value> {
    files
        .iter()
        .map(|(name, bytes, media)| {
            json!({
                "name":name,"sha256":hash(bytes),"byte_length":bytes.len(),"media_type":media
            })
        })
        .collect()
}

pub(crate) fn read_capture(conn: &Connection, sid: &str, id: &str) -> Result<Value> {
    feedback_discard::ensure_active(conn, sid, id)?;
    let (raw, digest): (String, String) = conn
        .query_row(
            "SELECT manifest,manifest_sha256 FROM feedback_captures WHERE id=?1 AND session_id=?2",
            params![id, sid],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?
        .ok_or_else(Error::missing)?;
    if hash(raw.as_bytes()) != digest {
        return Err(mismatch());
    }
    let manifest: Value = serde_json::from_str(&raw)?;
    if manifest["id"] != id || manifest["scope"]["session_id"] != sid {
        return Err(mismatch());
    }
    Ok(json!({"id":id,"session_id":sid,"manifest":manifest,"manifest_sha256":digest}))
}

pub(crate) fn read(store: &Store, sid: &str, id: &str) -> Result<Value> {
    read_capture(&*store.connection()?, sid, id)
}

pub(crate) fn create(store: &Store, sid: &str, mut input: CaptureInput) -> Result<(bool, Value)> {
    input.submission_id = normalized_uuid(&input.submission_id)?;
    input.attempt_id = normalized_uuid(&input.attempt_id)?;
    input.preview_id = input
        .preview_id
        .as_deref()
        .map(normalized_uuid)
        .transpose()?;
    input.slice_id = input.slice_id.as_deref().map(normalized_uuid).transpose()?;
    if input.event_id <= 0 || input.message_id.is_some_and(|id| id <= 0) {
        return Err(Error::invalid(
            "Select a stored event and its exact attempt",
        ));
    }
    if input.preview_id.is_none() && input.slice_id.is_some() {
        return Err(Error::reference(
            "A slice requires an explicitly selected archived preview",
        ));
    }
    if input.plate_number.is_some() && input.slice_id.is_none() {
        return Err(Error::reference(
            "A plate requires an explicitly selected slice and archived preview",
        ));
    }
    let request_hash = hash(&serde_json::to_vec(&input)?);
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    feedback_discard::check_submission(&tx, sid, &input.submission_id, &request_hash)?;
    let prior = tx.query_row(
        "SELECT id,request_sha256 FROM feedback_captures WHERE session_id=?1 AND submission_id=?2",
        params![sid,input.submission_id], |r| Ok((r.get::<_,String>(0)?,r.get::<_,String>(1)?)),
    ).optional()?;
    if let Some((id, digest)) = prior {
        if digest != request_hash {
            return Err(Error::new(
                409,
                "feedback_capture_conflict",
                "Submission ID already freezes a different capture",
            ));
        }
        return Ok((false, read_capture(&tx, sid, &id)?));
    }
    feedback_budget::reserve(&tx, 1)?;
    let mut operation = feedback::operation(
        &tx,
        sid,
        input.event_id,
        Some(&input.attempt_id),
        input.preview_id.as_deref(),
        input.message_id,
    )?;
    let preview_status = if input.preview_id.is_some() {
        "selected"
    } else {
        let exists: bool = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM previews WHERE session_id=?1)",
            [sid],
            |r| r.get(0),
        )?;
        if exists {
            "not_selected"
        } else {
            "not_archived"
        }
    };
    operation.selection["preview_status"] = json!(preview_status);
    let actions = feedback_actions::snapshot(&tx, sid)?;
    let content = feedback_content::collect(&tx, sid, operation.origin, input.event_id, &[])?;
    let process = if let Some(plate) = input.plate_number {
        let preview = input
            .preview_id
            .as_deref()
            .ok_or_else(|| Error::reference("A plate requires an archived preview"))?;
        let slice = input
            .slice_id
            .as_deref()
            .ok_or_else(|| Error::reference("A plate requires a slice"))?;
        // Slice jobs are executions distinct from CAD attempts; do not invent an event.
        operation.selection["slice_id"] = json!(slice);
        operation.selection["slice_execution_kind"] = json!("slice_job");
        operation.selection["plate_number"] = json!(plate);
        crate::slicing::feedback_plate(&tx, sid, preview, slice, plate)?
    } else {
        feedback::process(&tx, sid, &operation.version, input.slice_id.as_deref())?
    };
    let mut files = vec![
        feedback::json_file("version.json", &operation.version)?,
        feedback::json_file("actions.json", &actions)?,
        feedback::json_file("process.json", &process)?,
    ];
    files.extend(content.files);
    files.sort_by(|a, b| a.0.cmp(&b.0));
    let id = Uuid::new_v4().to_string();
    let (messages, events): (i64, i64) = tx.query_row(
        "SELECT (SELECT coalesce(max(id),0) FROM conversation_messages WHERE session_id=?1),
                (SELECT coalesce(max(id),0) FROM events WHERE session_id=?1)",
        [sid],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    let manifest = json!({"schema":"workbench-feedback-capture/v1","id":id,"created_at":now(&tx)?,
        "discard_policy":feedback_discard::POLICY,
        "scope":{"project_identity":"not_available","storage_scope":"current_api_data_store",
            "session_id":sid,"model_uid":operation.model_uid,"other_sessions":"excluded"},
        "selection":operation.selection,"cutoff":{"messages_through":messages,"events_through":events},
        "content":content.summary,"files":descriptors(&files),
        "limits":{"max_capture_bytes":MAX_CAPTURE_BYTES,"max_evidence":4,
            "max_archive_uncompressed_bytes":feedback_archive::MAX_BYTES},
        "late_evidence":"Only same-session immutable API evidence at or before these inclusive cutoffs",
        "not_collected":["browser_gestures","other_sessions","environment","credentials","model_internal_reasoning",
            "raw_tool_output","source_files","model_binaries","unselected_evidence"],
        "privacy_limitations":["Declared credential patterns only; no exhaustive secret detection","Selected normalized images are not OCR inspected"],
        "lifecycle":"immutable local capture; user description and explicit evidence selection deferred"});
    let raw = serde_json::to_string(&manifest)?;
    if files.iter().map(|(_, b, _)| b.len()).sum::<usize>() + raw.len() > MAX_CAPTURE_BYTES {
        return Err(Error::invalid("Feedback capture exceeds the 1 MiB limit"));
    }
    let manifest_sha = hash(raw.as_bytes());
    let mut additional = feedback_budget::row_bytes(
        &[
            &id,
            sid,
            &input.submission_id,
            &request_hash,
            &raw,
            &manifest_sha,
        ],
        &[],
        0,
    )?;
    for (name, bytes, media) in &files {
        additional += feedback_budget::row_bytes(&[&id, name, &hash(bytes), media], &[bytes], 0)?;
    }
    feedback_budget::reserve(&tx, additional)?;
    tx.execute("INSERT INTO feedback_captures(id,session_id,submission_id,request_sha256,manifest,manifest_sha256) VALUES(?1,?2,?3,?4,?5,?6)",
        params![id,sid,input.submission_id,request_hash,raw,manifest_sha])?;
    for (name, bytes, media) in files {
        tx.execute("INSERT INTO feedback_capture_files(capture_id,name,content,sha256,media_type) VALUES(?1,?2,?3,?4,?5)",
            params![id,name,bytes,hash(&bytes),media])?;
    }
    let result = read_capture(&tx, sid, &id)?;
    tx.commit()?;
    Ok((true, result))
}

fn frozen_files(conn: &Connection, capture: &Value) -> Result<Vec<File>> {
    let mut statement = conn.prepare("SELECT name,content,media_type,sha256 FROM feedback_capture_files WHERE capture_id=?1 ORDER BY name")?;
    let rows = statement.query_map([capture["id"].as_str()], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, Vec<u8>>(1)?,
            r.get::<_, String>(2)?,
            r.get::<_, String>(3)?,
        ))
    })?;
    let mut files = Vec::new();
    for row in rows {
        let (name, bytes, media, digest) = row?;
        if hash(&bytes) != digest || media != "application/json" {
            return Err(mismatch());
        }
        files.push((name, bytes, media));
    }
    if files.iter().map(|f| f.0.as_str()).collect::<Vec<_>>() != CORE_NAMES
        || json!(descriptors(&files)) != capture["manifest"]["files"]
    {
        return Err(mismatch());
    }
    Ok(files)
}

pub(crate) fn export(
    store: &Store,
    sid: &str,
    id: &str,
    mut input: ExportInput,
) -> Result<(bool, Value)> {
    input.submission_id = normalized_uuid(&input.submission_id)?;
    text(&input.expected, "expected", 8192)?;
    text(&input.actual, "actual", 8192)?;
    if let Some(value) = &input.description {
        text(value, "description", 8192)?;
    }
    let body = input
        .body
        .as_ref()
        .map(feedback_text::Body::project)
        .transpose()?;
    input.image_ids = input
        .image_ids
        .iter()
        .map(|id| normalized_uuid(id))
        .collect::<Result<_>>()?;
    let request_hash = hash(&serde_json::to_vec(
        &json!({"capture_id":id,"input":input}),
    )?);
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let capture = read_capture(&tx, sid, id)?;
    let prior = tx.query_row("SELECT id,request_sha256 FROM feedback_snapshots WHERE session_id=?1 AND submission_id=?2",
        params![sid,input.submission_id],|r| Ok((r.get::<_,String>(0)?,r.get::<_,String>(1)?))).optional()?;
    if let Some((id, digest)) = prior {
        if digest != request_hash {
            return Err(Error::new(
                409,
                "feedback_conflict",
                "Submission ID already freezes different feedback",
            ));
        }
        return Ok((false, feedback::receipt(&tx, sid, &id)?));
    }
    feedback_budget::reserve(&tx, 1)?;
    let mut files = frozen_files(&tx, &capture)?;
    let frozen = &capture["manifest"];
    let cutoff = &frozen["cutoff"];
    let evidence = feedback_content::collect_evidence(
        &tx,
        sid,
        &input.evidence,
        cutoff["messages_through"].as_i64().ok_or_else(mismatch)?,
        cutoff["events_through"].as_i64().ok_or_else(mismatch)?,
    )?;
    files.extend(evidence.files);
    let (image_files, images) =
        feedback_materials::selected(&tx, sid, id, &input.image_ids, input.evidence.len() + 1)?;
    files.extend(image_files);
    let body_descriptor = if let Some(body) = body {
        let file = feedback::json_file("user-body.json", &body)?;
        let descriptor = descriptors(std::slice::from_ref(&file)).remove(0);
        files.push(file);
        Some(descriptor)
    } else {
        None
    };
    let (expected, expected_stats) = feedback_content::clean_text(&input.expected, 8192);
    let (actual, actual_stats) = feedback_content::clean_text(&input.actual, 8192);
    let description = input
        .description
        .as_ref()
        .map(|v| feedback_content::clean_text(v, 8192));
    files.push(feedback::json_file(
        "feedback.json",
        &json!({"expected":expected,"actual":actual,
        "description":description.as_ref().map(|v| &v.0),"filtering":{"expected":expected_stats,
            "actual":actual_stats,"description":description.map(|v| v.1)}}),
    )?);
    files.sort_by(|a, b| a.0.cmp(&b.0));
    let feedback_id = Uuid::new_v4().to_string();
    let mut content = frozen["content"].clone();
    for key in ["redactions", "truncations", "dropped_fields"] {
        content[key] =
            json!(content[key].as_u64().unwrap_or(0) + evidence.summary[key].as_u64().unwrap_or(0));
    }
    content["explicit_evidence_count"] = json!(input.evidence.len());
    let mut manifest = json!({"schema":"workbench-feedback/v1","id":feedback_id,"created_at":now(&tx)?,
        "capture":{"id":id,"created_at":frozen["created_at"],"manifest_sha256":capture["manifest_sha256"],"files":frozen["files"]},
        "scope":frozen["scope"],"selection":frozen["selection"],"cutoff":cutoff,"content":content,
        "files":descriptors(&files),"manifest_self_hash":"excluded; archive digest is in the HTTP receipt",
        "limits":frozen["limits"],"late_evidence":frozen["late_evidence"],
        "not_collected":frozen["not_collected"],"privacy_limitations":frozen["privacy_limitations"],
        "lifecycle":"immutable local export of an earlier capture; no upload or issue creation"});
    if body_descriptor.is_some() || !input.image_ids.is_empty() {
        manifest["user_materials"] = json!({"body":body_descriptor,"images":images,
            "phase":"explicit user additions at export; frozen core files unchanged",
            "limits":{"body_serialized_bytes":feedback_text::MAX_BODY_BYTES,"image_count_per_capture":4,
                "image_bytes_each":2*1024*1024,"image_pixels_each_axis":2048,
                "image_bytes_per_capture":6*1024*1024},
            "rendering":"inert structured text and normalized PNG only; no HTML or external resource fetch"});
    }
    files.push(feedback::json_file("manifest.json", &manifest)?);
    let archive = feedback_archive::pack(&files)?;
    let manifest_raw = serde_json::to_string(&manifest)?;
    let archive_sha = hash(&archive);
    feedback_budget::reserve(
        &tx,
        feedback_budget::row_bytes(
            &[
                &feedback_id,
                sid,
                &input.submission_id,
                &request_hash,
                &manifest_raw,
                &archive_sha,
            ],
            &[&archive],
            0,
        )?,
    )?;
    tx.execute("INSERT INTO feedback_snapshots(id,session_id,submission_id,request_sha256,manifest,archive,archive_sha256) VALUES(?1,?2,?3,?4,?5,?6,?7)",
        params![feedback_id,sid,input.submission_id,request_hash,manifest_raw,archive,archive_sha])?;
    let result = feedback::receipt(&tx, sid, &feedback_id)?;
    tx.commit()?;
    Ok((true, result))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn feedback_capture_old_request_digest_ignores_absent_plate() {
        // Existing persisted capture deduplication hashes this exact typed JSON.
        let previous = r#"{"submission_id":"11111111-1111-4111-8111-111111111111","event_id":1,"attempt_id":"22222222-2222-4222-8222-222222222222","message_id":null,"preview_id":null,"slice_id":null}"#;
        let input: CaptureInput = serde_json::from_str(previous).unwrap();
        assert_eq!(serde_json::to_string(&input).unwrap(), previous);
    }

    #[test]
    fn feedback_capture_old_export_digest_ignores_absent_user_materials() {
        let previous = r#"{"submission_id":"11111111-1111-4111-8111-111111111111","expected":"expected","actual":"actual","description":null,"evidence":[]}"#;
        let input: ExportInput = serde_json::from_str(previous).unwrap();
        assert_eq!(serde_json::to_string(&input).unwrap(), previous);
    }
}
