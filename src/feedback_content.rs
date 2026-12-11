//! Bounded public-content projections. This module never opens paths or URLs.
use crate::{
    snapshot::hash,
    store::{Error, Result},
};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{collections::HashSet, io::Cursor};
use uuid::Uuid;

const HISTORY_BYTES: usize = 256 * 1024;
const CONTENT_BYTES: usize = 8 * 1024 * 1024;

#[derive(Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum EvidenceRef {
    MessageAttachment {
        message_id: i64,
        attachment_id: String,
    },
    Supplement {
        preview_id: String,
        supplement_id: String,
    },
}

pub(crate) struct Content {
    pub files: Vec<(String, Vec<u8>, String)>,
    pub summary: Value,
}

#[derive(Default)]
struct Stats {
    redactions: u64,
    truncations: u64,
    dropped_fields: usize,
}

impl Stats {
    fn text(&mut self, value: &str, limit: usize) -> String {
        let (text, stats) = clean_text(value, limit);
        self.redactions += stats["redactions"].as_u64().unwrap();
        self.truncations += stats["truncations"].as_u64().unwrap();
        text
    }

    fn fields(&mut self, value: &Value, allowed: &[&str]) {
        if let Some(object) = value.as_object() {
            self.dropped_fields += object
                .keys()
                .filter(|key| !allowed.contains(&key.as_str()))
                .count();
        }
    }
}

/// Conservative declared-pattern filter, not a general secret detector or OCR.
/// Filter before truncating so a credential beyond the output boundary is still removed.
pub fn clean_text(input: &str, max: usize) -> (String, Value) {
    let lower = input.to_ascii_lowercase();
    let token_char = |c: char| c.is_ascii_alphanumeric() || matches!(c, '_' | '-' | '.');
    let long_token = lower.split(|c| !token_char(c)).any(|word| {
        ["sk-", "ghp_", "github_pat_"]
            .iter()
            .any(|prefix| word.starts_with(prefix) && word.len() >= 20)
    });
    let assignment = [
        "openai_api_key",
        "api_key",
        "api-key",
        "apikey",
        "password",
        "passwd",
        "token",
        "access_token",
        "secret",
        "secret_key",
        "authorization",
    ]
    .iter()
    .any(|key| {
        lower.match_indices(key).any(|(offset, _)| {
            let before = lower[..offset].chars().next_back();
            if before.is_some_and(|c| c.is_ascii_alphanumeric() || c == '_') {
                return false;
            }
            let tail = lower[offset + key.len()..]
                .trim_start_matches(|c: char| c.is_whitespace() || matches!(c, '\"' | '\''));
            tail.strip_prefix(['=', ':'])
                .is_some_and(|value| !value.trim().is_empty())
        })
    });
    let bearer = lower.match_indices("bearer").any(|(offset, _)| {
        let before = lower[..offset].chars().next_back();
        let tail = &lower[offset + 6..];
        !before.is_some_and(|c| c.is_ascii_alphanumeric() || c == '_')
            && tail.starts_with(char::is_whitespace)
            && !tail.trim().is_empty()
    });
    let pem = lower.contains("-----begin ") && lower.contains("-----");
    let redacted = long_token || assignment || bearer || pem;
    let value = if redacted { "[REDACTED]" } else { input };
    let mut end = value.len().min(max);
    while !value.is_char_boundary(end) {
        end -= 1;
    }
    (
        value[..end].to_owned(),
        json!({"redactions":u64::from(redacted),
        "truncations":u64::from(end < value.len())}),
    )
}

fn bad() -> Error {
    Error::reference("Feedback evidence has an invalid or mismatched saved binding")
}
fn uuid(value: &Value) -> Result<&str> {
    value
        .as_str()
        .filter(|text| text.len() == 36 && Uuid::parse_str(text).is_ok())
        .ok_or_else(bad)
}
fn digest(value: &Value, length: usize) -> Result<&str> {
    value
        .as_str()
        .filter(|text| {
            text.len() == length
                && text
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        })
        .ok_or_else(bad)
}
fn string(value: &Value) -> Result<&str> {
    value.as_str().ok_or_else(bad)
}
fn count(value: &Value) -> Result<u64> {
    value.as_u64().ok_or_else(bad)
}
fn parse(text: &str) -> Result<Value> {
    serde_json::from_str(text).map_err(|_| bad())
}
fn vector(value: &Value, size: usize) -> Result<Value> {
    value
        .as_array()
        .filter(|a| a.len() == size && a.iter().all(|v| v.as_f64().is_some_and(f64::is_finite)))
        .ok_or_else(bad)?;
    Ok(value.clone())
}

fn owned_preview(conn: &Connection, sid: &str, pid: &str) -> Result<()> {
    if !conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM previews WHERE id=?1 AND session_id=?2)",
        params![pid, sid],
        |r| r.get::<_, bool>(0),
    )? {
        return Err(bad());
    }
    Ok(())
}

fn source_context(value: &Value, stats: &mut Stats) -> Result<Value> {
    if value.is_null() {
        return Ok(Value::Null);
    }
    stats.fields(
        value,
        &[
            "base_preview_id",
            "source_commit_id",
            "expected_input_revision",
            "clarification_of",
        ],
    );
    let base = if value["base_preview_id"].is_null() {
        Value::Null
    } else {
        json!(uuid(&value["base_preview_id"])?)
    };
    let commit = if value["source_commit_id"].is_null() {
        Value::Null
    } else {
        json!(digest(&value["source_commit_id"], 40)?)
    };
    let mut out = json!({"base_preview_id":base,"source_commit_id":commit,
        "expected_input_revision":count(&value["expected_input_revision"])?});
    if !value["clarification_of"].is_null() {
        out["clarification_of"] = json!(uuid(&value["clarification_of"])?)
    }
    Ok(out)
}

fn attachment_summary(
    conn: &Connection,
    sid: &str,
    value: &Value,
    stats: &mut Stats,
) -> Result<Value> {
    stats.fields(value, &["id", "preview_id", "source"]);
    let pid = uuid(&value["preview_id"])?;
    owned_preview(conn, sid, pid)?;
    let kind = string(&value["source"]["kind"])?;
    if !matches!(
        kind,
        "annotation" | "edge_loop" | "view_ink" | "section_contour"
    ) {
        return Err(bad());
    }
    Ok(json!({"id":stats.text(string(&value["id"])?,256),"preview_id":pid,"kind":kind}))
}

fn source_tool(value: &Value, stats: &mut Stats) -> Result<Value> {
    use crate::source_edit::SourceObservation;
    // Ignore unknown fields while only accepting the four existing typed observations.
    let kind = string(&value["tool"])?;
    let keys: &[&str] = match kind {
        "create_source_file" => &["tool", "path", "sha256", "byte_length"],
        "list_source" => &["tool", "source_commit_id", "file_count"],
        "read_source" => &["tool", "path", "first_line", "last_line", "sha256"],
        "patch_source" => &["tool", "path", "sha256"],
        _ => return Err(bad()),
    };
    stats.fields(value, keys);
    let mut out = json!({"tool":kind});
    if kind == "list_source" {
        out["source_commit_id"] = json!(digest(&value["source_commit_id"], 40)?);
        let n = count(&value["file_count"])?;
        if n > 4096 {
            return Err(bad());
        }
        out["file_count"] = json!(n);
    } else {
        let path = string(&value["path"])?;
        crate::source_edit::validate_source_path(path).map_err(|_| bad())?;
        if clean_text(path, 256).0 != path {
            return Err(bad());
        }
        out["path"] = json!(path);
        out["sha256"] = json!(digest(&value["sha256"], 64)?);
        if kind == "create_source_file" {
            let n = count(&value["byte_length"])?;
            if n > CONTENT_BYTES as u64 {
                return Err(bad());
            }
            out["byte_length"] = json!(n);
        } else if kind == "read_source" {
            let first = count(&value["first_line"])?;
            let last = count(&value["last_line"])?;
            if first == 0 || last < first || last > 1_000_000 {
                return Err(bad());
            }
            out["first_line"] = json!(first);
            out["last_line"] = json!(last);
        }
    }
    serde_json::from_value::<SourceObservation>(out.clone()).map_err(|_| bad())?;
    Ok(out)
}

fn event_projection(
    id: i64,
    aid: &str,
    pid: Option<&str>,
    kind: &str,
    payload: &Value,
    stats: &mut Stats,
) -> Result<Value> {
    uuid(&json!(aid))?;
    if let Some(pid) = pid {
        uuid(&json!(pid))?;
    }
    let known = matches!(
        kind,
        "attempt_started"
            | "attempt_resumed"
            | "attempt_corrected"
            | "attempt_finished"
            | "checkpoint"
            | "preview"
            | "progress"
            | "supplement"
            | "attempt_stop_requested"
            | "attempt_stop_cleanup"
    );
    let mut out =
        json!({"id":id,"attempt_id":aid,"preview_id":pid,"kind":if known {kind} else {"omitted"}});
    if !known {
        stats.fields(payload, &[]);
        return Ok(out);
    }
    stats.fields(
        payload,
        &[
            "message",
            "outcome",
            "stage",
            "source_tool",
            "input_revision",
            "previous_attempt_id",
        ],
    );
    for key in ["message", "outcome"] {
        if let Some(text) = payload[key].as_str() {
            out[key] = json!(stats.text(text, 2048));
        }
    }
    if let Some(stage @ ("cad_build" | "scripted_reply" | "scripted_tool" | "source_tool")) =
        payload["stage"].as_str()
    {
        out["stage"] = json!(stage);
    }
    if let Some(revision) = payload["input_revision"].as_u64() {
        out["input_revision"] = json!(revision);
    }
    if let Some(previous) = payload["previous_attempt_id"]
        .as_str()
        .filter(|p| Uuid::parse_str(p).is_ok())
    {
        out["previous_attempt_id"] = json!(previous);
    }
    if !payload["source_tool"].is_null() {
        match source_tool(&payload["source_tool"], stats) {
            Ok(tool) => out["source_tool"] = tool,
            Err(_) => {
                stats.dropped_fields += 1;
                out["source_tool_omitted"] = json!(true);
            }
        }
    }
    Ok(out)
}

fn history(
    conn: &Connection,
    sid: &str,
    messages: bool,
    anchor: Option<i64>,
    stats: &mut Stats,
) -> Result<(Vec<u8>, Value)> {
    let (table, limit, key) = if messages {
        ("conversation_messages", 100, "messages")
    } else {
        ("events", 200, "events")
    };
    let (total, upper): (u64, Option<i64>) = conn.query_row(
        &format!("SELECT COUNT(*),MAX(id) FROM {table} WHERE session_id=?1"),
        [sid],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    let mut values = Vec::new();
    if messages {
        let mut statement = conn.prepare("SELECT m.id,m.text,m.attachments,i.context FROM conversation_messages m LEFT JOIN conversation_source_inputs i ON i.message_id=m.id WHERE m.session_id=?1 AND (m.id IN (SELECT id FROM conversation_messages WHERE session_id=?1 ORDER BY id DESC LIMIT 100) OR m.id=?2) ORDER BY m.id DESC")?;
        let rows = statement.query_map(params![sid, anchor], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, Option<String>>(3)?,
            ))
        })?;
        for row in rows {
            let (id, text, attachments, context) = row?;
            let attachments = parse(&attachments)?;
            let summaries = attachments
                .as_array()
                .ok_or_else(bad)?
                .iter()
                .map(|a| attachment_summary(conn, sid, a, stats))
                .collect::<Result<Vec<_>>>()?;
            let context = context
                .as_deref()
                .map(parse)
                .transpose()?
                .unwrap_or(Value::Null);
            values.push(json!({"id":id,"text":stats.text(&text,8192),"source_context":source_context(&context,stats)?,"attachments":summaries}));
        }
    } else {
        let mut statement = conn.prepare("SELECT id,attempt_id,preview_id,kind,payload FROM events WHERE session_id=?1 AND (id IN (SELECT id FROM events WHERE session_id=?1 ORDER BY id DESC LIMIT 200) OR id=?2) ORDER BY id DESC")?;
        let rows = statement.query_map(params![sid, anchor], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, Option<String>>(2)?,
                r.get::<_, String>(3)?,
                r.get::<_, String>(4)?,
            ))
        })?;
        for row in rows {
            let (id, aid, pid, kind, payload) = row?;
            values.push(event_projection(
                id,
                &aid,
                pid.as_deref(),
                &kind,
                &parse(&payload)?,
                stats,
            )?);
        }
    }
    // Reserve the selected row, then keep the newest complete rows within both caps.
    values.reverse();
    let bytes = loop {
        let bytes = serde_json::to_vec(&json!({"session_id":sid,key:values}))?;
        if bytes.len() <= HISTORY_BYTES && values.len() <= limit {
            break bytes;
        }
        let removable = values
            .iter()
            .position(|v| Some(v["id"].as_i64().unwrap()) != anchor)
            .ok_or_else(|| {
                Error::invalid("Selected feedback history row exceeds its byte limit")
            })?;
        values.remove(removable);
    };
    let outside = anchor.is_some_and(|id| !values.iter().any(|v| v["id"] == id));
    let summary = json!({"total":total,"exported":values.len(),"omitted":total.saturating_sub(values.len() as u64),
        "row_limit":limit,"byte_limit":HISTORY_BYTES,"byte_length":bytes.len(),"upper_cursor":upper,
        "first_exported":values.first().map(|v|v["id"].clone()),"last_exported":values.last().map(|v|v["id"].clone()),
        "anchor_outside_window":outside,"anchor_reserved":anchor.is_some() && !outside});
    Ok((bytes, summary))
}

fn plane(value: &Value, stats: &mut Stats) -> Result<Value> {
    stats.fields(
        value,
        &[
            "origin",
            "normal",
            "horizontal_axis",
            "vertical_axis",
            "units",
            "coordinate_system",
            "view_direction",
        ],
    );
    let mut out = json!({});
    for key in ["origin", "normal", "horizontal_axis", "vertical_axis"] {
        out[key] = vector(&value[key], 3)?;
    }
    Ok(out)
}

fn same_cut(captured: &Value, kernel: &Value) -> bool {
    // The saved display basis may rotate around the cut normal. The CAD worker
    // receives only origin/normal and chooses its own canonical display basis.
    ["origin", "normal"].iter().all(|key| {
        captured[*key]
            .as_array()
            .zip(kernel[*key].as_array())
            .is_some_and(|(a, b)| {
                a.len() == 3
                    && b.len() == 3
                    && a.iter().zip(b).all(|(a, b)| {
                        a.as_f64().zip(b.as_f64()).is_some_and(|(a, b)| {
                            a.is_finite() && b.is_finite() && (a - b).abs() <= 1e-7
                        })
                    })
            })
    })
}

fn section(value: &Value, stats: &mut Stats) -> Result<Value> {
    stats.fields(
        value,
        &[
            "schema",
            "section_id",
            "revision",
            "identity",
            "plane",
            "status",
            "brep",
            "edges",
            "isolated_points_mm",
            "coincident_faces",
        ],
    );
    if value["schema"] != "cad-plane-section/v1" {
        return Err(bad());
    }
    let status = string(&value["status"])?;
    if !matches!(status, "intersected" | "coincident" | "contact" | "empty") {
        return Err(bad());
    }
    let brep = if value["brep"].is_null() {
        Value::Null
    } else {
        json!({"sha256":digest(&value["brep"]["sha256"],64)?})
    };
    Ok(
        json!({"schema":"cad-plane-section/v1","section_id":stats.text(string(&value["section_id"])?,256),
        "revision":count(&value["revision"])?,"plane":plane(&value["plane"],stats)?,"status":status,"brep":brep,
        "edge_count":value["edges"].as_array().ok_or_else(bad)?.len(),
        "isolated_point_count":value["isolated_points_mm"].as_array().ok_or_else(bad)?.len(),
        "coincident_face_count":value["coincident_faces"].as_array().ok_or_else(bad)?.len(),
        "drawing_omitted":true}),
    )
}

fn attachment(
    conn: &Connection,
    sid: &str,
    mid: i64,
    id: &str,
    stats: &mut Stats,
) -> Result<Value> {
    if mid <= 0 || id.trim().is_empty() || id.len() > 256 {
        return Err(bad());
    }
    let value = crate::conversation::saved_attachment(conn, sid, mid, id)
        .map_err(|error| if error.status == 404 { bad() } else { error })?;
    let mut out = attachment_summary(conn, sid, &value, stats)?;
    let pid = uuid(&value["preview_id"])?;
    out["binding"] = crate::feedback::preview_binding(conn, pid, sid)?;
    out["message_id"] = json!(mid);
    let source = &value["source"];
    let kind = string(&source["kind"])?;
    if matches!(kind, "section_contour")
        || (kind == "view_ink" && source["frame"]["kind"] == "section")
    {
        let identity: String = conn.query_row(
            "SELECT cad_identity FROM preview_snapshots WHERE preview_id=?1",
            [pid],
            |r| r.get(0),
        )?;
        if source["section"]["identity"] != parse(&identity)? {
            return Err(bad());
        }
    }
    let mut projected = json!({"kind":kind});
    match kind {
        "annotation" => {
            stats.fields(source, &["kind", "annotation", "view"]);
            let annotation = &source["annotation"];
            stats.fields(annotation, &["id", "text", "reference"]);
            let reference = &annotation["reference"];
            stats.fields(reference, &["preview_id", "kind", "entity_id"]);
            if reference["preview_id"] != pid
                || !matches!(reference["kind"].as_str(), Some("part" | "face" | "edge"))
            {
                return Err(bad());
            }
            projected["annotation"] = json!({"id":uuid(&annotation["id"])?,"text":stats.text(string(&annotation["text"])?,8192),
                "reference":{"preview_id":pid,"kind":reference["kind"],"entity_id":stats.text(string(&reference["entity_id"])?,256)}});
        }
        "edge_loop" => {
            stats.fields(source, &["kind", "ring", "view"]);
            let ring = &source["ring"];
            stats.fields(
                ring,
                &["loop_id", "closed", "edge_references", "face_boundaries"],
            );
            if ring["closed"] != true {
                return Err(bad());
            }
            projected["ring"] = json!({"loop_id":stats.text(string(&ring["loop_id"])?,256),"closed":true,
                "edge_count":ring["edge_references"].as_array().ok_or_else(bad)?.len(),
                "face_boundary_count":ring["face_boundaries"].as_array().ok_or_else(bad)?.len(),"references_omitted":true});
        }
        "view_ink" => {
            stats.fields(
                source,
                &[
                    "kind", "drawing", "points", "aspect", "frame", "text", "anchors", "section",
                ],
            );
            let drawing = string(&source["drawing"])?;
            if !matches!(drawing, "lasso" | "brush" | "text" | "arrow") {
                return Err(bad());
            }
            projected["drawing"] = json!(drawing);
            projected["point_count"] = json!(source["points"].as_array().ok_or_else(bad)?.len());
            if let Some(text) = source["text"].as_str() {
                projected["text"] = json!(stats.text(text, 8192));
            }
            match source["frame"]["kind"].as_str() {
                Some("model") => {
                    let glb_hash: Option<String> = conn.query_row(
                        "SELECT sha256 FROM snapshot_artifacts WHERE preview_id=?1 AND name='model.glb'",
                        [pid],|r|r.get(0),
                    ).optional()?;
                    if glb_hash.as_deref() != Some(digest(&source["frame"]["glb_sha256"], 64)?) {
                        return Err(bad());
                    }
                    projected["frame"] = json!({"kind":"model","glb_sha256":digest(&source["frame"]["glb_sha256"],64)?});
                }
                Some("section") => {
                    let digest = digest(&source["frame"]["brep_sha256"], 64)?;
                    if source["section"]["brep"]["sha256"] != digest
                        || source["section"]["section_id"] != source["frame"]["section_id"]
                        || source["section"]["revision"] != source["frame"]["revision"]
                        || !same_cut(&source["frame"]["plane"], &source["section"]["plane"])
                    {
                        return Err(bad());
                    }
                    projected["section"] = section(&source["section"], stats)?;
                }
                _ => return Err(bad()),
            }
            projected["drawing_coordinates_omitted"] = json!(true);
        }
        "section_contour" => {
            stats.fields(
                source,
                &[
                    "kind",
                    "name",
                    "plane",
                    "view",
                    "section_id",
                    "revision",
                    "brep_sha256",
                    "edge_ordinal",
                    "section",
                    "endpoint",
                ],
            );
            if source["section"]["section_id"] != source["section_id"]
                || source["section"]["revision"] != source["revision"]
                || source["section"]["brep"]["sha256"] != digest(&source["brep_sha256"], 64)?
                || !same_cut(&source["plane"], &source["section"]["plane"])
            {
                return Err(bad());
            }
            let ordinal = count(&source["edge_ordinal"])?;
            if ordinal == 0
                || !source["section"]["edges"]
                    .as_array()
                    .ok_or_else(bad)?
                    .iter()
                    .any(|e| e["brep_edge_ordinal"] == ordinal)
            {
                return Err(bad());
            }
            projected["name"] = json!(stats.text(string(&source["name"])?, 256));
            projected["edge_ordinal"] = json!(ordinal);
            projected["section"] = section(&source["section"], stats)?;
            if let Some(endpoint @ ("start" | "end")) = source["endpoint"].as_str() {
                projected["endpoint"] = json!(endpoint);
            }
        }
        _ => return Err(bad()),
    }
    projected["view_pose_omitted"] = json!(true);
    out["source"] = projected;
    Ok(out)
}

fn validate_png(bytes: &[u8]) -> Result<()> {
    if bytes.len() > 2 * 1024 * 1024 || !bytes.starts_with(b"\x89PNG\r\n\x1a\n") {
        return Err(bad());
    }
    // Only raster chunks produced by the normalizer; no text/exif/trailing payloads.
    let mut offset = 8;
    let mut ended = false;
    while offset + 12 <= bytes.len() {
        let length = u32::from_be_bytes(bytes[offset..offset + 4].try_into().unwrap()) as usize;
        let end = offset
            .checked_add(length)
            .and_then(|n| n.checked_add(12))
            .filter(|n| *n <= bytes.len())
            .ok_or_else(bad)?;
        let kind = &bytes[offset + 4..offset + 8];
        if !matches!(kind, b"IHDR" | b"PLTE" | b"tRNS" | b"IDAT" | b"IEND") {
            return Err(bad());
        }
        offset = end;
        if kind == b"IEND" {
            ended = true;
            break;
        }
    }
    if !ended || offset != bytes.len() {
        return Err(bad());
    }
    let mut reader = image::ImageReader::with_format(Cursor::new(bytes), image::ImageFormat::Png);
    let mut limits = image::Limits::default();
    limits.max_image_width = Some(2048);
    limits.max_image_height = Some(2048);
    limits.max_alloc = Some(32 * 1024 * 1024);
    reader.limits(limits);
    reader.decode().map_err(|_| bad())?;
    Ok(())
}

fn supplement(
    conn: &Connection,
    sid: &str,
    pid: &str,
    id: &str,
    index: usize,
    event_upper: i64,
    stats: &mut Stats,
) -> Result<(Value, Option<Vec<u8>>)> {
    uuid(&json!(pid))?;
    uuid(&json!(id))?;
    let binding = crate::feedback::preview_binding(conn, pid, sid)?;
    let row = conn.query_row("SELECT e.id,e.session_id,e.attempt_id,e.preview_id,e.kind,e.payload,s.content,s.sha256,s.media_type,a.session_id,p.attempt_id FROM preview_supplements s JOIN events e ON e.id=s.event_id JOIN attempts a ON a.id=e.attempt_id JOIN previews p ON p.id=s.preview_id WHERE s.preview_id=?1 AND s.id=?2 AND e.id<=?3",params![pid,id,event_upper],|r| Ok((r.get::<_,i64>(0)?,r.get::<_,String>(1)?,r.get::<_,String>(2)?,r.get::<_,String>(3)?,r.get::<_,String>(4)?,r.get::<_,String>(5)?,r.get::<_,Option<Vec<u8>>>(6)?,r.get::<_,Option<String>>(7)?,r.get::<_,Option<String>>(8)?,r.get::<_,String>(9)?,r.get::<_,String>(10)?))).optional()?.ok_or_else(bad)?;
    let (
        event,
        session,
        attempt,
        preview,
        kind,
        payload,
        content,
        stored_hash,
        media,
        attempt_session,
        preview_attempt,
    ) = row;
    if session != sid
        || attempt_session != sid
        || preview != pid
        || kind != "supplement"
        || attempt != preview_attempt
    {
        return Err(bad());
    }
    let payload = parse(&payload)?;
    stats.fields(&payload, &["material"]);
    let material = &payload["material"];
    if material["id"] != id {
        return Err(bad());
    }
    let kind = string(&material["kind"])?;
    let mut out = json!({"kind":"supplement","preview_id":pid,"supplement_id":id,"event_id":event,"attempt_id":attempt,"binding":binding,"material":{"kind":kind}});
    if kind == "text" {
        stats.fields(material, &["kind", "id", "text"]);
        if content.is_some()
            || stored_hash.is_some()
            || media.is_some()
            || !material["asset"].is_null()
        {
            return Err(bad());
        }
        out["material"]["text"] = json!(stats.text(string(&material["text"])?, 8192));
        return Ok((out, None));
    }
    let bytes = content.ok_or_else(bad)?;
    let media = media.ok_or_else(bad)?;
    let sha = stored_hash.ok_or_else(bad)?;
    let descriptor = &material["asset"];
    stats.fields(descriptor, &["url", "media_type", "sha256", "byte_length"]);
    if bytes.len() > 4 * 1024 * 1024
        || sha != hash(&bytes)
        || descriptor["sha256"] != sha
        || descriptor["byte_length"] != bytes.len()
        || descriptor["media_type"] != media
        || descriptor["url"] != format!("/v1/previews/{pid}/supplements/{id}/asset")
    {
        return Err(bad());
    }
    out["original_asset"] = json!({"sha256":sha,"byte_length":bytes.len(),"media_type":media});
    match kind {
        "image" if media == "image/png" => {
            stats.fields(material, &["kind", "id", "alt", "asset"]);
            validate_png(&bytes)?;
            out["material"]["alt"] = json!(stats.text(string(&material["alt"])?, 256));
            out["material"]["file"] = json!(format!("evidence/{index:04}.png"));
            Ok((out, Some(bytes)))
        }
        "section" if media == "application/json" => {
            stats.fields(material, &["kind", "id", "title", "plane", "asset"]);
            let envelope: Value = serde_json::from_slice(&bytes).map_err(|_| bad())?;
            stats.fields(&envelope, &["preview_id", "cad_identity", "result"]);
            let identity = conn.query_row(
                "SELECT cad_identity FROM preview_snapshots WHERE preview_id=?1",
                [pid],
                |r| r.get::<_, String>(0),
            )?;
            let identity = parse(&identity)?;
            let result = &envelope["result"];
            if envelope["preview_id"] != pid
                || envelope["cad_identity"] != identity
                || result["identity"] != identity
                || result["section_id"] != id
                || result["revision"] != 0
                || result["plane"] != material["plane"]
            {
                return Err(bad());
            }
            out["material"]["title"] = json!(stats.text(string(&material["title"])?, 256));
            out["material"]["section"] = section(result, stats)?;
            Ok((out, None))
        }
        _ => Err(Error::reference(
            "Feedback supports only saved text, normalized PNG and section summaries",
        )),
    }
}

pub(crate) fn collect(
    conn: &Connection,
    sid: &str,
    anchor_message: Option<i64>,
    anchor_event: i64,
    evidence: &[EvidenceRef],
) -> Result<Content> {
    // The one-step API keeps its current-state semantics. Its caller holds the
    // same transaction while reading history and evidence.
    let mut content = collect_evidence(conn, sid, evidence, i64::MAX, i64::MAX)?;
    let mut stats = Stats::default();
    let (messages, message_summary) = history(conn, sid, true, anchor_message, &mut stats)?;
    let (events, mut event_summary) = history(conn, sid, false, Some(anchor_event), &mut stats)?;
    let trace = crate::feedback_trace::collect(conn, sid, anchor_event)?;
    let mut event_file: Value = serde_json::from_slice(&events)?;
    event_file["operation_trace"] = trace;
    // Keep the original whole-file history bound after embedding the selected
    // attempt's independently bounded trace. Never remove the selected anchor.
    let events = loop {
        let bytes = serde_json::to_vec(&event_file)?;
        if bytes.len() <= HISTORY_BYTES {
            break bytes;
        }
        let rows = event_file["events"].as_array_mut().ok_or_else(bad)?;
        let index = rows
            .iter()
            .position(|row| row["id"] != anchor_event)
            .ok_or_else(|| {
                Error::invalid("Selected feedback event and trace exceed the history limit")
            })?;
        rows.remove(index);
    };
    let rows = event_file["events"].as_array().ok_or_else(bad)?;
    event_summary["exported"] = json!(rows.len());
    event_summary["omitted"] = json!(
        event_summary["total"]
            .as_u64()
            .unwrap_or(0)
            .saturating_sub(rows.len() as u64)
    );
    event_summary["byte_length"] = json!(events.len());
    event_summary["first_exported"] = rows
        .first()
        .map(|row| row["id"].clone())
        .unwrap_or(Value::Null);
    event_summary["last_exported"] = rows
        .last()
        .map(|row| row["id"].clone())
        .unwrap_or(Value::Null);
    content.files.splice(
        0..0,
        [
            ("messages.json".into(), messages, "application/json".into()),
            ("events.json".into(), events, "application/json".into()),
        ],
    );
    check_content_size(&content.files)?;
    content.summary["history"] = json!({"messages":message_summary,"events":event_summary});
    for (key, extra) in [
        ("redactions", stats.redactions),
        ("truncations", stats.truncations),
        ("dropped_fields", stats.dropped_fields as u64),
    ] {
        content.summary[key] = json!(content.summary[key].as_u64().unwrap() + extra);
    }
    Ok(content)
}

fn check_content_size(files: &[(String, Vec<u8>, String)]) -> Result<()> {
    if files.iter().map(|(_, bytes, _)| bytes.len()).sum::<usize>() > CONTENT_BYTES {
        return Err(Error::invalid("Feedback content exceeds 8 MiB"));
    }
    Ok(())
}

/// Project only explicitly selected saved evidence at the supplied capture
/// high-water marks. No history is read or reconstructed here. The caller must
/// hold a transaction, just as for `collect`; IDs are durable insertion cursors,
/// not a defense against direct database replacement or SQL tampering.
pub(crate) fn collect_evidence(
    conn: &Connection,
    sid: &str,
    evidence: &[EvidenceRef],
    message_upper: i64,
    event_upper: i64,
) -> Result<Content> {
    if message_upper < 0 || event_upper < 0 {
        return Err(Error::invalid(
            "Feedback capture cursors must be nonnegative",
        ));
    }
    if evidence.len() > 4 {
        return Err(Error::invalid(
            "Feedback accepts at most four explicit evidence references",
        ));
    }
    uuid(&json!(sid))?;
    if !conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM sessions WHERE id=?1)",
        [sid],
        |r| r.get::<_, bool>(0),
    )? {
        return Err(bad());
    }
    let mut stats = Stats::default();
    let mut files = Vec::new();
    let mut seen = HashSet::new();
    for (offset, reference) in evidence.iter().enumerate() {
        if !seen.insert(serde_json::to_string(reference)?) {
            return Err(Error::invalid(
                "Feedback evidence references must be unique",
            ));
        }
        let index = offset + 1;
        let (value, image) = match reference {
            EvidenceRef::MessageAttachment {
                message_id,
                attachment_id,
            } => {
                if *message_id > message_upper {
                    return Err(Error::reference(
                        "Selected message evidence was not present at the capture cutoff",
                    ));
                }
                (
                    attachment(conn, sid, *message_id, attachment_id, &mut stats)?,
                    None,
                )
            }
            EvidenceRef::Supplement {
                preview_id,
                supplement_id,
            } => supplement(
                conn,
                sid,
                preview_id,
                supplement_id,
                index,
                event_upper,
                &mut stats,
            )?,
        };
        files.push((
            format!("evidence/{index:04}.json"),
            serde_json::to_vec(&value)?,
            "application/json".into(),
        ));
        if let Some(bytes) = image {
            files.push((
                format!("evidence/{index:04}.png"),
                bytes,
                "image/png".into(),
            ));
        }
    }
    check_content_size(&files)?;
    Ok(Content {
        files,
        summary: json!({"redactions":stats.redactions,"truncations":stats.truncations,"dropped_fields":stats.dropped_fields,
        "explicit_evidence_count":evidence.len(),
        "text_filter":"declared-credential-patterns/v1","no_browser_collection":true,"no_ocr":true,
        "omitted_categories":["raw_tool_payloads","internal_reasoning","goals","checkpoints","source_files","environment","host_paths","unselected_evidence","browser_state","drawing_coordinates","view_poses"]}),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    const SID: &str = "11111111-1111-4111-8111-111111111111";
    const OTHER: &str = "22222222-2222-4222-8222-222222222222";
    const AID: &str = "33333333-3333-4333-8333-333333333333";
    const PID: &str = "44444444-4444-4444-8444-444444444444";

    fn database() -> Connection {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(include_str!("schema.sql")).unwrap();
        for sid in [SID, OTHER] {
            conn.execute("INSERT INTO sessions(id,model_uid) VALUES (?1,?1)", [sid])
                .unwrap();
        }
        conn.execute("INSERT INTO attempts(id,session_id,input_revision,goal,workspace_path) VALUES (?1,?2,1,'PRIVATE GOAL','/private/path')",params![AID,SID]).unwrap();
        conn
    }

    fn saved_preview(conn: &Connection) {
        let stl = b"synthetic stored STL";
        let identity = json!({"model_uid":SID,"preview_id":PID,"part_id":"part-1","version":"v1","geometry_sha256":hash(b"synthetic BREP")});
        let manifest = serde_json::to_vec(&json!({"identity":identity,"parameters":{}})).unwrap();
        conn.execute("INSERT INTO previews(id,session_id,attempt_id,input_revision,source_python,parameters,geometry_refs,stl,sha256) VALUES (?1,?2,?3,1,'private source','{}','[]',?4,?5)",params![PID,SID,AID,stl.as_slice(),hash(stl)]).unwrap();
        conn.execute("INSERT INTO preview_snapshots(preview_id,cad_identity,manifest_sha256) VALUES (?1,?2,?3)",params![PID,identity.to_string(),hash(&manifest)]).unwrap();
        conn.execute("INSERT INTO snapshot_artifacts(preview_id,name,content,sha256,media_type) VALUES (?1,'manifest.json',?2,?3,'application/json')",params![PID,manifest,hash(&manifest)]).unwrap();
    }

    fn saved_message(conn: &Connection, label: &str) -> i64 {
        let attachment = json!({"id":label,"preview_id":PID,"source":{"kind":"annotation","annotation":{
            "id":"55555555-5555-4555-8555-555555555555","text":"visible saved label",
            "reference":{"preview_id":PID,"kind":"face","entity_id":"face-1"}},"view":{}}});
        conn.execute("INSERT INTO conversation_messages(session_id,submission_id,request_sha256,text,attachments) VALUES (?1,?2,'synthetic','visible message',?3)",params![SID,label,json!([attachment]).to_string()]).unwrap();
        conn.last_insert_rowid()
    }

    fn saved_text_supplement(conn: &Connection, id: &str) -> i64 {
        let payload = json!({"material":{"kind":"text","id":id,"text":"saved text evidence"}});
        conn.execute("INSERT INTO events(session_id,attempt_id,preview_id,kind,payload) VALUES (?1,?2,?3,'supplement',?4)",params![SID,AID,PID,payload.to_string()]).unwrap();
        let event = conn.last_insert_rowid();
        conn.execute("INSERT INTO preview_supplements(preview_id,id,event_id,request_sha256) VALUES (?1,?2,?3,'synthetic')",params![PID,id,event]).unwrap();
        event
    }

    #[test]
    fn captured_message_evidence_rejects_later_rows_without_reading_history() {
        let conn = database();
        saved_preview(&conn);
        let first = saved_message(&conn, "first");
        let selected = [EvidenceRef::MessageAttachment {
            message_id: first,
            attachment_id: "first".into(),
        }];
        let captured = collect_evidence(&conn, SID, &selected, first, 0).unwrap();
        assert_eq!(captured.files.len(), 1);
        assert_eq!(captured.files[0].0, "evidence/0001.json");
        assert!(captured.summary.get("history").is_none());
        let later = saved_message(&conn, "later");
        // This deliberately invalid unrelated history would break a history
        // projection. Evidence-only collection must not read it or source inputs.
        conn.execute("INSERT INTO conversation_messages(session_id,submission_id,request_sha256,text,attachments) VALUES (?1,'unrelated','synthetic','not selected','not JSON')",[SID]).unwrap();
        conn.execute("DROP TABLE conversation_source_inputs", [])
            .unwrap();
        let after = collect_evidence(&conn, SID, &selected, first, 0).unwrap();
        assert_eq!(after.files, captured.files);
        assert_eq!(after.summary, captured.summary);
        let late_ref = [EvidenceRef::MessageAttachment {
            message_id: later,
            attachment_id: "later".into(),
        }];
        assert_eq!(
            collect_evidence(&conn, SID, &late_ref, first, 0)
                .err()
                .unwrap()
                .status,
            422
        );
        assert_eq!(
            collect_evidence(&conn, OTHER, &selected, later, 0)
                .err()
                .unwrap()
                .status,
            422
        );
        assert_eq!(
            collect_evidence(&conn, SID, &selected, 0, 0)
                .err()
                .unwrap()
                .status,
            422
        );
    }

    #[test]
    fn captured_supplement_requires_its_event_before_the_cutoff() {
        let conn = database();
        saved_preview(&conn);
        let first_id = "66666666-6666-4666-8666-666666666666";
        let later_id = "77777777-7777-4777-8777-777777777777";
        let first = saved_text_supplement(&conn, first_id);
        let selected = [EvidenceRef::Supplement {
            preview_id: PID.into(),
            supplement_id: first_id.into(),
        }];
        let captured = collect_evidence(&conn, SID, &selected, 0, first).unwrap();
        let later = saved_text_supplement(&conn, later_id);
        assert!(later > first);
        assert_eq!(
            collect_evidence(&conn, SID, &selected, 0, first)
                .unwrap()
                .files,
            captured.files
        );
        let late_ref = [EvidenceRef::Supplement {
            preview_id: PID.into(),
            supplement_id: later_id.into(),
        }];
        assert_eq!(
            collect_evidence(&conn, SID, &late_ref, 0, first)
                .err()
                .unwrap()
                .status,
            422
        );
        assert_eq!(
            collect_evidence(&conn, SID, &selected, 0, 0)
                .err()
                .unwrap()
                .status,
            422
        );
        assert_eq!(
            collect_evidence(&conn, OTHER, &selected, 0, later)
                .err()
                .unwrap()
                .status,
            422
        );
        // The old one-step collector still sees current saved evidence.
        let current = collect(&conn, SID, None, later, &late_ref).unwrap();
        assert!(
            current
                .files
                .iter()
                .any(|(name, _, _)| name == "events.json")
        );
        assert!(
            current
                .files
                .iter()
                .any(|(name, _, _)| name == "evidence/0001.json")
        );
        assert_eq!(current.summary["history"]["events"]["exported"], 2);
    }

    #[test]
    fn evidence_only_requires_valid_cursors_and_retains_reference_limits() {
        let conn = database();
        let empty = collect_evidence(&conn, SID, &[], 0, 0).unwrap();
        assert!(empty.files.is_empty());
        assert_eq!(empty.summary["explicit_evidence_count"], 0);
        assert!(collect_evidence(&conn, SID, &[], -1, 0).is_err());
        assert!(collect_evidence(&conn, SID, &[], 0, -1).is_err());
        saved_preview(&conn);
        let message = saved_message(&conn, "selected");
        let repeated = (0..2)
            .map(|_| EvidenceRef::MessageAttachment {
                message_id: message,
                attachment_id: "selected".into(),
            })
            .collect::<Vec<_>>();
        assert!(collect_evidence(&conn, SID, &repeated, message, 0).is_err());
        let excessive = (0..5)
            .map(|_| EvidenceRef::MessageAttachment {
                message_id: message,
                attachment_id: "selected".into(),
            })
            .collect::<Vec<_>>();
        assert!(collect_evidence(&conn, SID, &excessive, message, 0).is_err());
    }

    #[test]
    fn credential_patterns_are_removed_before_utf8_truncation() {
        for secret in [
            "OPENAI_API_KEY=synthetic",
            "OPENAI_API_KEY\n=synthetic",
            "api_key\r\n :synthetic",
            "Authorization: Basic synthetic",
            "bearer synthetic",
            "password: synthetic",
            "\"api_key\":\"synthetic\"",
            "secret=synthetic",
            "token = synthetic",
            "sk-synthetic000000000000000",
            "ghp_synthetic000000000000000",
            "github_pat_synthetic000000000000",
            "-----BEGIN RSA PRIVATE KEY-----\nsynthetic",
        ] {
            let (text, stats) = clean_text(&format!("{} {secret}", "visible".repeat(100)), 8192);
            assert_eq!(text, "[REDACTED]", "{secret}");
            assert_eq!(stats, json!({"redactions":1,"truncations":0}));
        }
        assert_eq!(
            clean_text("两字符", 7),
            ("两字".into(), json!({"redactions":0,"truncations":1}))
        );
        assert_eq!(
            clean_text("token count 42; no credentials", 8192).0,
            "token count 42; no credentials"
        );
    }

    #[test]
    fn history_is_scoped_bounded_ordered_and_never_serializes_private_payloads() {
        fn assert_no_private_fields(value: &Value) {
            match value {
                Value::Object(fields) => {
                    for (key, value) in fields {
                        assert!(
                            !matches!(key.as_str(), "checkpoint" | "raw" | "workspace_path"),
                            "private field exported: {key}"
                        );
                        assert_no_private_fields(value);
                    }
                }
                Value::Array(values) => values.iter().for_each(assert_no_private_fields),
                _ => {}
            }
        }

        let conn = database();
        for i in 0..210 {
            conn.execute("INSERT INTO conversation_messages(session_id,submission_id,request_sha256,text,attachments) VALUES (?1,?2,'hash',?3,'[]')",params![SID,i.to_string(),"界".repeat(3000)]).unwrap();
            conn.execute("INSERT INTO events(session_id,attempt_id,kind,payload) VALUES (?1,?2,'progress',?3)",params![SID,AID,json!({"message":"visible progress","stage":"cad_build","raw":"PRIVATE RAW","checkpoint":{"files":"PRIVATE CODE"},"workspace_path":"PRIVATE WORKSPACE"}).to_string()]).unwrap();
        }
        conn.execute("INSERT INTO conversation_messages(session_id,submission_id,request_sha256,text,attachments) VALUES (?1,'other','hash','OTHER SESSION','[]')",[OTHER]).unwrap();
        let content = collect(&conn, SID, Some(1), 1, &[]).unwrap();
        assert_eq!(content.summary["history"]["events"]["exported"], 200);
        assert_eq!(
            content.summary["history"]["messages"]["anchor_outside_window"],
            false
        );
        assert_eq!(
            content.summary["history"]["messages"]["anchor_reserved"],
            true
        );
        assert_eq!(
            content.summary["history"]["events"]["anchor_reserved"],
            true
        );
        assert!(
            content.summary["history"]["messages"]["exported"]
                .as_u64()
                .unwrap()
                < 100
        );
        for (name, bytes, _) in &content.files {
            assert!(bytes.len() <= HISTORY_BYTES);
            let text = std::str::from_utf8(bytes).unwrap();
            for secret in ["PRIVATE", "OTHER SESSION"] {
                assert!(!text.contains(secret), "private content exported: {secret}");
            }
            let json: Value = serde_json::from_slice(bytes).unwrap();
            // Field names must be absent, while public kind/scope text may
            // legitimately describe a checkpoint without exporting its data.
            assert_no_private_fields(&json);
            let rows = json[if name == "messages.json" {
                "messages"
            } else {
                "events"
            }]
            .as_array()
            .unwrap();
            assert_eq!(rows.first().unwrap()["id"], 1);
            assert_eq!(rows.last().unwrap()["id"], 210);
            assert!(
                rows.windows(2)
                    .all(|w| w[0]["id"].as_i64() < w[1]["id"].as_i64())
            );
        }
        assert_eq!(
            conn.query_row("SELECT COUNT(*) FROM events", [], |r| r.get::<_, u64>(0))
                .unwrap(),
            210
        );
    }

    #[test]
    fn source_tool_projection_revalidates_paths_hashes_and_ranges() {
        let mut stats = Stats::default();
        let good = json!({"tool":"read_source","path":"model.py","first_line":1,"last_line":10,"sha256":"a".repeat(64),"raw":"PRIVATE"});
        let projected = source_tool(&good, &mut stats).unwrap();
        assert!(projected.get("raw").is_none());
        for (field, value) in [
            ("path", json!("../key.py")),
            ("sha256", json!("not-a-hash")),
            ("first_line", json!(0)),
            ("last_line", json!(0)),
        ] {
            let mut bad = good.clone();
            bad[field] = value;
            assert!(source_tool(&bad, &mut stats).is_err());
        }
        let event = event_projection(
            1,
            AID,
            None,
            "progress",
            &json!({"message":"api_key=synthetic","source_tool":{"tool":"shell","raw":"secret"}}),
            &mut stats,
        )
        .unwrap();
        assert_eq!(event["message"], "[REDACTED]");
        assert_eq!(event["source_tool_omitted"], true);
    }

    #[test]
    fn explicit_evidence_never_falls_back_to_another_session_or_a_path() {
        let conn = database();
        conn.execute("INSERT INTO conversation_messages(session_id,submission_id,request_sha256,text,attachments) VALUES (?1,'other','hash','other','[]')",[OTHER]).unwrap();
        let request = EvidenceRef::MessageAttachment {
            message_id: 1,
            attachment_id: "/tmp/private".into(),
        };
        assert_eq!(
            collect(&conn, SID, None, 1, &[request])
                .err()
                .unwrap()
                .status,
            422
        );
        assert!(serde_json::from_value::<EvidenceRef>(json!({"kind":"message_attachment","message_id":1,"attachment_id":"a","path":"/tmp/private"})).is_err());
        assert!(
            collect(
                &conn,
                SID,
                None,
                1,
                &(0..5)
                    .map(|i| EvidenceRef::MessageAttachment {
                        message_id: i,
                        attachment_id: "a".into()
                    })
                    .collect::<Vec<_>>()
            )
            .is_err()
        );
    }

    #[test]
    fn normalized_png_allows_raster_but_rejects_trailing_or_text_metadata() {
        let image = image::DynamicImage::new_rgb8(2, 2);
        let mut bytes = Cursor::new(Vec::new());
        image.write_to(&mut bytes, image::ImageFormat::Png).unwrap();
        let mut bytes = bytes.into_inner();
        validate_png(&bytes).unwrap();
        bytes.extend_from_slice(b"token=synthetic");
        assert!(validate_png(&bytes).is_err());
    }

    #[test]
    fn section_projection_drops_unknown_payload_without_requiring_intersection() {
        let value = json!({"schema":"cad-plane-section/v1","section_id":"saved","revision":0,"status":"empty",
            "plane":{"origin":[0,0,2],"normal":[0,0,1],"horizontal_axis":[1,0,0],"vertical_axis":[0,1,0],"raw":"PRIVATE"},
            "brep":null,"edges":[],"isolated_points_mm":[],"coincident_faces":[],"raw":"PRIVATE"});
        let mut stats = Stats::default();
        let result = section(&value, &mut stats).unwrap();
        assert_eq!(result["status"], "empty");
        assert!(!result.to_string().contains("PRIVATE"));
        assert_eq!(stats.dropped_fields, 2);
    }

    #[test]
    fn saved_section_may_have_a_rotated_display_basis() {
        let captured = json!({"origin":[0,0,2],"normal":[0,0,1],"horizontal_axis":[0,1,0],"vertical_axis":[-1,0,0]});
        let mut kernel = json!({"origin":[0,0,2],"normal":[0,0,1],"horizontal_axis":[1,0,0],"vertical_axis":[0,1,0]});
        assert!(same_cut(&captured, &kernel));
        kernel["origin"] = json!([0, 0, 3]);
        assert!(!same_cut(&captured, &kernel));
    }
}
