//! Explicit local feedback snapshots. Never read caller paths, URLs or process state.
use crate::{
    feedback_actions, feedback_archive, feedback_budget,
    feedback_content::{self, EvidenceRef},
    slicing::SlicePlan,
    snapshot::hash,
    store::{Error, Result, Store, parse, text},
};
use rusqlite::{Connection, OptionalExtension, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use uuid::Uuid;

pub(crate) const REQUEST_LIMIT: usize = 64 * 1024;

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct FeedbackInput {
    submission_id: String,
    event_id: i64,
    preview_id: String,
    #[serde(default)]
    message_id: Option<i64>,
    expected: String,
    actual: String,
    #[serde(default)]
    description: Option<String>,
    #[serde(default)]
    evidence: Vec<EvidenceRef>,
    #[serde(default)]
    slice_id: Option<String>,
}

fn uuid(value: &str) -> Result<()> {
    if Uuid::parse_str(value).is_err() {
        return Err(Error::invalid("Expected a UUID identifier"));
    }
    Ok(())
}

fn digest(value: &str, length: usize) -> bool {
    value.len() == length
        && value
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}

fn parameter_context(value: &Value) -> (Value, usize, u64, u64) {
    fn numeric(value: &Value) -> bool {
        value.is_number()
            || value
                .as_array()
                .is_some_and(|rows| rows.len() <= 64 && rows.iter().all(numeric))
    }
    let mut parameters = serde_json::Map::new();
    let (mut omitted, mut redactions, mut truncations) = (0, 0, 0);
    if let Some(values) = value.as_object() {
        for (key, value) in values {
            let lower = key.to_ascii_lowercase();
            let (safe_key, stats) = feedback_content::clean_text(key, 64);
            redactions += stats["redactions"].as_u64().unwrap_or(0);
            truncations += stats["truncations"].as_u64().unwrap_or(0);
            if parameters.len() < 64
                && safe_key == *key
                && key.len() <= 64
                && key.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_')
                && !["key", "token", "secret", "password", "authorization"]
                    .iter()
                    .any(|v| lower.contains(v))
                && (numeric(value) || (key == "units" && value == "mm"))
            {
                parameters.insert(key.clone(), value.clone());
            } else {
                omitted += 1;
            }
        }
    }
    (Value::Object(parameters), omitted, redactions, truncations)
}

/// Read only the immutable archive binding; source files and model binaries are not exported.
pub(crate) fn preview_binding(conn: &Connection, pid: &str, sid: &str) -> Result<Value> {
    uuid(pid)?;
    let row = conn
        .query_row(
            "SELECT p.attempt_id,p.input_revision,p.base_preview_id,p.sha256,length(p.stl),
         s.cad_identity,s.manifest_sha256,a.content,a.sha256,c.commit_id
         FROM previews p JOIN preview_snapshots s ON s.preview_id=p.id
         JOIN snapshot_artifacts a ON a.preview_id=p.id AND a.name='manifest.json'
         LEFT JOIN preview_source_commits c ON c.preview_id=p.id
         WHERE p.id=?1 AND p.session_id=?2",
            params![pid, sid],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, i64>(1)?,
                    r.get::<_, Option<String>>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, i64>(4)?,
                    parse(r.get(5)?)?,
                    r.get::<_, String>(6)?,
                    r.get::<_, Vec<u8>>(7)?,
                    r.get::<_, String>(8)?,
                    r.get::<_, Option<String>>(9)?,
                ))
            },
        )
        .optional()?
        .ok_or_else(|| Error::reference("Archived preview must belong to this session"))?;
    let (aid, revision, base, stl_hash, stl_len, identity, manifest_hash, raw, asset_hash, commit) =
        row;
    if hash(&raw) != manifest_hash
        || asset_hash != manifest_hash
        || !digest(&manifest_hash, 64)
        || !digest(&stl_hash, 64)
        || commit.as_ref().is_some_and(|v| !digest(v, 40))
    {
        return Err(Error::new(
            409,
            "feedback_archive_mismatch",
            "Archive binding failed its digest check",
        ));
    }
    let manifest: Value = serde_json::from_slice(&raw)?;
    if manifest["identity"] != identity {
        return Err(Error::reference(
            "Archive identity does not match its manifest",
        ));
    }
    let mut safe_identity = serde_json::Map::new();
    let mut redactions = 0;
    let mut truncations = 0;
    for key in [
        "model_uid",
        "preview_id",
        "part_id",
        "version",
        "geometry_sha256",
    ] {
        let value = identity[key]
            .as_str()
            .ok_or_else(|| Error::reference("Invalid archived CAD identity"))?;
        let (safe, stats) = feedback_content::clean_text(value, 256);
        redactions += stats["redactions"].as_u64().unwrap_or(0);
        truncations += stats["truncations"].as_u64().unwrap_or(0);
        safe_identity.insert(key.into(), json!(safe));
    }
    // Parameters are optional context, not an arbitrary metadata or source-code export.
    let (parameters, omitted, param_redactions, param_truncations) =
        parameter_context(&manifest["parameters"]);
    redactions += param_redactions;
    truncations += param_truncations;
    Ok(json!({"preview_id":pid,"session_id":sid,"attempt_id":aid,
        "input_revision":revision,"base_preview_id":base,"cad_identity":safe_identity,
        "manifest_sha256":manifest_hash,"source_commit_id":commit,
        "model_stl":{"sha256":stl_hash,"byte_length":stl_len},"parameters":parameters,
        "parameter_fields_omitted":omitted,"redactions":redactions,"truncations":truncations,
        "included_model_or_source_bytes":false}))
}

pub(crate) fn process(
    conn: &Connection,
    sid: &str,
    preview: &Value,
    slice: Option<&str>,
) -> Result<Value> {
    let Some(slice) = slice else {
        return Ok(
            json!({"status":"not_selected","reason":"No archived slice selected; process presets and environment were not collected"}),
        );
    };
    uuid(slice)?;
    let row = conn.query_row(
        "SELECT j.approval_id,j.plan,j.state,j.receipt_sha256,a.manifest_sha256,a.model_stl_sha256
         FROM slice_jobs j JOIN model_approvals a ON a.id=j.approval_id
         JOIN previews p ON p.id=a.preview_id WHERE j.id=?1 AND p.id=?2 AND p.session_id=?3",
        params![slice,preview["preview_id"].as_str(),sid],
        |r| Ok((r.get::<_,String>(0)?,r.get::<_,String>(1)?,r.get::<_,String>(2)?,
            r.get::<_,Option<String>>(3)?,r.get::<_,String>(4)?,r.get::<_,String>(5)?)),
    ).optional()?.ok_or_else(|| Error::reference("Slice must belong to the selected archived preview"))?;
    if row.4 != preview["manifest_sha256"]
        || row.5 != preview["model_stl"]["sha256"]
        || row.3.as_ref().is_some_and(|v| !digest(v, 64))
    {
        return Err(Error::reference(
            "Slice approval does not match the selected archive",
        ));
    }
    let plan: SlicePlan = serde_json::from_str(&row.1)?;
    Ok(
        json!({"status":"selected","slice_id":slice,"approval_id":row.0,
        "plan":plan,"state":row.2,"receipt_sha256":row.3,
        "preset_files":"not_collected","raw_slicer_output":"excluded"}),
    )
}

pub(crate) fn json_file(name: &str, value: &Value) -> Result<(String, Vec<u8>, String)> {
    Ok((
        name.to_owned(),
        serde_json::to_vec_pretty(value)?,
        "application/json".into(),
    ))
}

pub(crate) fn receipt(conn: &Connection, sid: &str, id: &str) -> Result<Value> {
    conn.query_row(
        "SELECT manifest,archive_sha256,length(archive) FROM feedback_snapshots WHERE id=?1 AND session_id=?2",
        params![id,sid],
        |r| Ok(json!({"id":id,"session_id":sid,"manifest":parse(r.get(0)?)?,
            "archive":{"sha256":r.get::<_,String>(1)?,"byte_length":r.get::<_,i64>(2)?,
                "media_type":"application/gzip","download_url":format!("/v1/sessions/{sid}/feedback/{id}/bundle")}})),
    ).optional()?.ok_or_else(Error::missing)
}

pub(crate) fn read(store: &Store, sid: &str, id: &str) -> Result<Value> {
    receipt(&*store.connection()?, sid, id)
}

pub(crate) fn download(store: &Store, sid: &str, id: &str) -> Result<(Vec<u8>, String)> {
    let result: (Vec<u8>, String) = store
        .connection()?
        .query_row(
            "SELECT archive,archive_sha256 FROM feedback_snapshots WHERE id=?1 AND session_id=?2",
            params![id, sid],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?
        .ok_or_else(Error::missing)?;
    if hash(&result.0) != result.1 {
        return Err(Error::new(
            409,
            "feedback_archive_mismatch",
            "Frozen feedback failed its digest check",
        ));
    }
    Ok(result)
}

pub(crate) struct Operation {
    pub version: Value,
    pub selection: Value,
    pub origin: Option<i64>,
    pub model_uid: String,
}

/// Bind to an explicit saved operation. No current-session or newest-version fallback.
pub(crate) fn operation(
    conn: &Connection,
    sid: &str,
    event_id: i64,
    attempt_id: Option<&str>,
    preview_id: Option<&str>,
    message_id: Option<i64>,
) -> Result<Operation> {
    let (aid, kind, revision, base, state, model_uid): (
        String,
        String,
        i64,
        Option<String>,
        String,
        String,
    ) = conn
        .query_row(
            "SELECT a.id,e.kind,a.input_revision,a.base_preview_id,a.state,s.model_uid
         FROM events e JOIN attempts a ON a.id=e.attempt_id JOIN sessions s ON s.id=a.session_id
         WHERE e.id=?1 AND e.session_id=?2 AND a.session_id=?2",
            params![event_id, sid],
            |r| {
                Ok((
                    r.get(0)?,
                    r.get(1)?,
                    r.get(2)?,
                    r.get(3)?,
                    r.get(4)?,
                    r.get(5)?,
                ))
            },
        )
        .optional()?
        .ok_or_else(|| Error::reference("Selected event must belong to this session"))?;
    if attempt_id.is_some_and(|id| id != aid) {
        return Err(Error::reference(
            "Selected event does not belong to the specified attempt",
        ));
    }
    let version = match preview_id {
        Some(pid) => preview_binding(conn, pid, sid)?,
        None => Value::Null,
    };
    let role = if let Some(pid) = preview_id {
        if version["attempt_id"] == aid {
            Some("result")
        } else if base.as_deref() == Some(pid) {
            Some("base")
        } else {
            return Err(Error::reference(
                "Selected version must be this operation's base or result",
            ));
        }
    } else {
        None
    };
    let origin: Option<i64> = conn.query_row(
        "SELECT c.message_id FROM conversation_source_inputs c JOIN conversation_messages m ON m.id=c.message_id
         WHERE c.attempt_id=?1 AND m.session_id=?2",
        params![aid,sid],|r| r.get(0),
    ).optional()?;
    if message_id.is_some() && message_id != origin {
        return Err(Error::reference(
            "Selected message must be the persisted source of this operation",
        ));
    }
    let (kind, kind_stats) = feedback_content::clean_text(&kind, 128);
    Ok(Operation {
        version,
        origin,
        model_uid,
        selection: json!({"event_id":event_id,"event_kind":kind,"event_kind_filtering":kind_stats,
            "attempt_id":aid,"input_revision":revision,"attempt_state":state,
            "preview_id":preview_id,"preview_role":role,"origin_message_id":origin,
            "origin_message_status":if origin.is_some(){"bound"}else{"not_available"}}),
    })
}

pub(crate) fn create(store: &Store, sid: &str, mut input: FeedbackInput) -> Result<(bool, Value)> {
    uuid(&input.submission_id)?;
    input.submission_id = Uuid::parse_str(&input.submission_id).unwrap().to_string();
    uuid(&input.preview_id)?;
    if input.event_id <= 0 || input.message_id.is_some_and(|id| id <= 0) || input.evidence.len() > 4
    {
        return Err(Error::invalid(
            "Select one stored event and at most four evidence references",
        ));
    }
    text(&input.expected, "expected", 8192)?;
    text(&input.actual, "actual", 8192)?;
    if let Some(value) = &input.description {
        text(value, "description", 8192)?;
    }
    let request_hash = hash(&serde_json::to_vec(&input)?);
    let mut conn = store.connection()?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let prior = tx.query_row(
        "SELECT id,request_sha256 FROM feedback_snapshots WHERE session_id=?1 AND submission_id=?2",
        params![sid,input.submission_id],|r| Ok((r.get::<_,String>(0)?,r.get::<_,String>(1)?)),
    ).optional()?;
    if let Some((id, digest)) = prior {
        if digest != request_hash {
            return Err(Error::new(
                409,
                "feedback_conflict",
                "Submission ID already freezes different feedback",
            ));
        }
        return Ok((false, receipt(&tx, sid, &id)?));
    }
    feedback_budget::reserve(&tx, 1)?;
    let operation = operation(
        &tx,
        sid,
        input.event_id,
        None,
        Some(&input.preview_id),
        input.message_id,
    )?;
    let version = operation.version;
    let origin = operation.origin;
    let (expected, expected_stats) = feedback_content::clean_text(&input.expected, 8192);
    let (actual, actual_stats) = feedback_content::clean_text(&input.actual, 8192);
    let description = input
        .description
        .as_ref()
        .map(|v| feedback_content::clean_text(v, 8192));
    let written = json!({"expected":expected,"actual":actual,
        "description":description.as_ref().map(|v| &v.0),
        "filtering":{"expected":expected_stats,"actual":actual_stats,
            "description":description.map(|v| v.1)}});
    let actions = feedback_actions::snapshot(&tx, sid)?;
    let content = feedback_content::collect(&tx, sid, origin, input.event_id, &input.evidence)?;
    let process = process(&tx, sid, &version, input.slice_id.as_deref())?;
    let mut files = vec![
        json_file("feedback.json", &written)?,
        json_file("version.json", &version)?,
        json_file("actions.json", &actions)?,
        json_file("process.json", &process)?,
    ];
    files.extend(content.files);
    files.sort_by(|a, b| a.0.cmp(&b.0));
    let id = Uuid::new_v4().to_string();
    let created_at: String =
        tx.query_row("SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')", [], |r| {
            r.get(0)
        })?;
    let event_upper: i64 = tx.query_row(
        "SELECT coalesce(max(id),0) FROM events WHERE session_id=?1",
        [sid],
        |r| r.get(0),
    )?;
    let message_upper: i64 = tx.query_row(
        "SELECT coalesce(max(id),0) FROM conversation_messages WHERE session_id=?1",
        [sid],
        |r| r.get(0),
    )?;
    let entries: Vec<Value> = files
        .iter()
        .map(|(name, bytes, media)| {
            json!({
        "name":name,"sha256":hash(bytes),"byte_length":bytes.len(),"media_type":media})
        })
        .collect();
    // Do not include caller EvidenceRef strings or raw event payload in this envelope.
    let manifest = json!({"schema":"workbench-feedback/v1","id":id,"created_at":created_at,
        "scope":{"project_identity":"not_available","storage_scope":"current_api_data_store",
            "session_id":sid,"model_uid":operation.model_uid,"other_sessions":"excluded"},
        "selection":operation.selection,
        "cutoff":{"events_through":event_upper,"messages_through":message_upper},
        "content":content.summary,"files":entries,"manifest_self_hash":"excluded; archive digest is in the HTTP receipt",
        "limits":{"max_evidence":4,"max_archive_uncompressed_bytes":feedback_archive::MAX_BYTES},
        "not_collected":["browser_gestures","other_sessions","environment","credentials","model_internal_reasoning",
            "raw_tool_output","source_files","model_binaries","unselected_evidence"],
        "privacy_limitations":["Declared credential patterns only; no exhaustive secret detection","Selected normalized images are not OCR inspected"],
        "lifecycle":"immutable local snapshot; no upload or issue creation"});
    files.push(json_file("manifest.json", &manifest)?);
    let archive = feedback_archive::pack(&files)?;
    let manifest_raw = serde_json::to_string(&manifest)?;
    let archive_sha = hash(&archive);
    feedback_budget::reserve(
        &tx,
        feedback_budget::row_bytes(
            &[
                &id,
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
    tx.execute(
        "INSERT INTO feedback_snapshots(id,session_id,submission_id,request_sha256,manifest,archive,archive_sha256)
         VALUES(?1,?2,?3,?4,?5,?6,?7)",
        params![id,sid,input.submission_id,request_hash,manifest_raw,archive,archive_sha],
    )?;
    let result = receipt(&tx, sid, &id)?;
    tx.commit()?;
    Ok((true, result))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn feedback_parameter_names_cannot_bypass_declared_credential_filter() {
        let sentinel = "ghp_SYNTHETIC_PUBLIC_TEST_CREDENTIAL_12345";
        let input = json!({sentinel:1,"fan_opening_radius":10.0,"units":"mm",
            "arbitrary_text":"raw source or credentials","nested":{"raw":"not exported"}});
        let (filtered, omitted, redactions, _) = parameter_context(&input);
        assert_eq!(filtered, json!({"fan_opening_radius":10.0,"units":"mm"}));
        assert_eq!(omitted, 3);
        assert_eq!(redactions, 1);
        assert!(!serde_json::to_string(&filtered).unwrap().contains(sentinel));
    }
}
