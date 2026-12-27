//! Bounded observations on existing attempt events, never a second event bus.
use crate::{
    source_edit::SourceObservation,
    store::{Error, Result, Store, event},
};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::time::{Instant, SystemTime, UNIX_EPOCH};
use uuid::Uuid;

const MAX_ELAPSED_MS: u64 = 600_000;

pub struct StageClock {
    id: String,
    started_unix_ms: u64,
    started: Instant,
}

impl StageClock {
    pub fn start() -> Self {
        Self {
            id: Uuid::new_v4().to_string(),
            started: Instant::now(),
            started_unix_ms: SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|v| v.as_millis().min(u64::MAX as u128) as u64)
                .unwrap_or(0),
        }
    }
    pub fn id(&self) -> &str {
        &self.id
    }
    pub fn started_unix_ms(&self) -> u64 {
        self.started_unix_ms
    }
    pub fn elapsed_ms(&self) -> u64 {
        self.started.elapsed().as_millis().min(u64::MAX as u128) as u64
    }
    pub fn tool(&self, tool: ToolName, status: ToolStatus) -> ToolTiming {
        ToolTiming {
            call_id: self.id.clone(),
            tool,
            started_unix_ms: self.started_unix_ms,
            elapsed_ms: (status != ToolStatus::Started).then(|| self.elapsed_ms()),
            status,
        }
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum ToolName {
    ListSource,
    ReadSource,
    PatchSource,
    CreateSourceFile,
    BuildSource,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum ToolStatus {
    Started,
    Completed,
    Failed,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ToolTiming {
    pub call_id: String,
    pub tool: ToolName,
    pub started_unix_ms: u64,
    pub elapsed_ms: Option<u64>,
    pub status: ToolStatus,
}

impl ToolTiming {
    pub fn validate(&self) -> Result<()> {
        if Uuid::parse_str(&self.call_id).is_err()
            || self.started_unix_ms == 0
            || self.elapsed_ms.is_some_and(|v| v > MAX_ELAPSED_MS)
            || (self.status == ToolStatus::Started) != self.elapsed_ms.is_none()
        {
            return Err(Error::invalid("Invalid bounded tool timing"));
        }
        Ok(())
    }
    pub fn matches_observation(&self, observation: &SourceObservation) -> bool {
        matches!(
            (self.tool, observation),
            (ToolName::ListSource, SourceObservation::ListSource { .. })
                | (ToolName::ReadSource, SourceObservation::ReadSource { .. })
                | (ToolName::PatchSource, SourceObservation::PatchSource { .. })
                | (
                    ToolName::CreateSourceFile,
                    SourceObservation::CreateSourceFile { .. }
                )
        )
    }
}

/// Only called inside the new message transaction, before the event is visible.
/// Replay returns before this point. No acceptance or timing is fabricated for chat.
pub(crate) fn admit(conn: &Connection, sid: &str, message: i64, clock: &StageClock) -> Result<()> {
    let binding: Option<(String, String)> = conn.query_row(
        "SELECT i.attempt_id,m.submission_id FROM conversation_source_inputs i JOIN conversation_messages m ON m.id=i.message_id WHERE i.message_id=?1 AND m.session_id=?2 AND i.attempt_id IS NOT NULL",
        params![message,sid], |r| Ok((r.get(0)?,r.get(1)?))).optional()?;
    let Some((aid, operation_id)) = binding else {
        return Ok(());
    };
    let row: (i64,String) = conn.query_row(
        "SELECT id,payload FROM events WHERE session_id=?1 AND attempt_id=?2 AND kind IN ('attempt_started','attempt_corrected')",
        params![sid,aid], |r| Ok((r.get(0)?,r.get(1)?)))?;
    let mut payload: Value = serde_json::from_str(&row.1)?;
    if clock.started_unix_ms() == 0 || clock.elapsed_ms() > MAX_ELAPSED_MS {
        return Ok(());
    }
    payload["api_acceptance"] = json!({"schema":"api-message-admission/v1", "operation_id":operation_id,
        "message_id":message,"started_unix_ms":clock.started_unix_ms(),"elapsed_ms":clock.elapsed_ms(),
        "observer":"api","scope":"decoded_message_validation_to_admission_before_commit"});
    conn.execute(
        "UPDATE events SET payload=?1 WHERE id=?2 AND session_id=?3 AND attempt_id=?4",
        params![payload.to_string(), row.0, sid, aid],
    )?;
    Ok(())
}

/// The caller may omit this for older coordinators; absence is reported as missing.
pub(crate) fn validate_build_call(conn: &Connection, aid: &str, call: Option<&str>) -> Result<()> {
    let Some(call) = call else {
        return Ok(());
    };
    if Uuid::parse_str(call).is_err() {
        return Err(Error::invalid("Build call ID must be a UUID"));
    }
    let mut statement =
        conn.prepare("SELECT payload FROM events WHERE attempt_id=?1 AND kind='progress'")?;
    let mut count = 0;
    for payload in statement.query_map([aid], |row| row.get::<_, String>(0))? {
        let value: Value = serde_json::from_str(&payload?)?;
        if let Ok(timing) = serde_json::from_value::<ToolTiming>(value["tool_timing"].clone())
            && timing.call_id == call
            && timing.validate().is_ok()
            && timing.tool == ToolName::BuildSource
            && timing.status == ToolStatus::Started
            && value["stage"] == "cad_build"
        {
            count += 1;
        }
    }
    if count != 1 {
        return Err(Error::reference(
            "Build call must identify one start in this exact attempt",
        ));
    }
    Ok(())
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct RunnerRecord {
    status: String,
    container_id: Option<String>,
    elapsed_ms: Option<u64>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct CadRecord {
    build_id: String,
    tool_call_id: Option<String>,
    phase: String,
    started_unix_ms: u64,
    elapsed_ms: Option<u64>,
    runner: RunnerRecord,
    cleanup_confirmed: Option<bool>,
    outcome: String,
    error_code: Option<String>,
    preview_id: Option<String>,
    source_commit_id: Option<String>,
}

fn hex(value: &str, len: usize) -> bool {
    value.len() == len
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

pub(crate) fn project_cad(value: &Value) -> Option<Value> {
    let record: CadRecord = serde_json::from_value(value.clone()).ok()?;
    if Uuid::parse_str(&record.build_id).is_err()
        || record.started_unix_ms == 0
        || record
            .tool_call_id
            .as_ref()
            .is_some_and(|id| Uuid::parse_str(id).is_err())
        || record
            .preview_id
            .as_ref()
            .is_some_and(|id| Uuid::parse_str(id).is_err())
        || record
            .source_commit_id
            .as_ref()
            .is_some_and(|id| !hex(id, 40))
        || record
            .runner
            .container_id
            .as_ref()
            .is_some_and(|id| !hex(id, 64))
        || record.elapsed_ms.is_some_and(|v| v > MAX_ELAPSED_MS)
        || record.runner.elapsed_ms.is_some_and(|v| v > MAX_ELAPSED_MS)
        || !matches!(record.phase.as_str(), "requested" | "finished" | "archived")
        || !matches!(
            record.outcome.as_str(),
            "running" | "succeeded" | "failed" | "cancelled"
        )
        || !matches!(
            record.runner.status.as_str(),
            "not_started"
                | "start_requested"
                | "exited_success"
                | "failed"
                | "timeout"
                | "cancelled"
        )
        || record.error_code.as_ref().is_some_and(|code| {
            !matches!(
                code.as_str(),
                "source_build_failed"
                    | "snapshot_limit"
                    | "source_build_timeout"
                    | "source_build_cancelled"
                    | "agent_cleanup_pending"
                    | "bad_input"
                    | "invalid_reference"
                    | "stale_attempt"
                    | "internal_error"
                    | "other_error"
            )
        })
    {
        return None;
    }
    if record.phase == "requested" {
        if record.elapsed_ms.is_some() || record.outcome != "running" || record.preview_id.is_some()
        {
            return None;
        }
    } else if record.elapsed_ms.is_none() {
        return None;
    }
    if record.phase == "archived"
        && (record.outcome != "succeeded"
            || record.preview_id.is_none()
            || record.source_commit_id.is_none()
            || record.cleanup_confirmed != Some(true)
            || record.runner.status != "exited_success")
    {
        return None;
    }
    serde_json::to_value(record).ok()
}

/// Supervisor-only observation: append to this attempt even if it was superseded.
/// It never changes session state, lifts a write fence or publishes geometry.
pub(crate) fn record_cad(store: &Store, aid: &str, revision: i64, record: Value) -> Result<()> {
    let record = project_cad(&record).ok_or_else(|| Error::invalid("Invalid CAD observation"))?;
    let mut conn = store.connection()?;
    let tx = conn.transaction()?;
    let sid: String = tx.query_row(
        "SELECT session_id FROM attempts WHERE id=?1 AND input_revision=?2",
        params![aid, revision],
        |row| row.get(0),
    )?;
    validate_build_call(&tx, aid, record["tool_call_id"].as_str())?;
    if let Some(preview) = record["preview_id"].as_str() {
        let commit: Option<String> = tx.query_row("SELECT c.commit_id FROM previews p JOIN preview_source_commits c ON c.preview_id=p.id WHERE p.id=?1 AND p.attempt_id=?2 AND p.session_id=?3",
            params![preview,aid,sid], |row| row.get(0)).optional()?;
        if commit.as_deref() != record["source_commit_id"].as_str() {
            return Err(Error::reference(
                "CAD observation must bind its exact archived result",
            ));
        }
    }
    let message = match record["phase"].as_str() {
        Some("requested") => "已接收隔离 CAD 构建请求。",
        Some("archived") => "该次 CAD 构建结果已归档。",
        _ if record["outcome"] == "succeeded" => "隔离 CAD 已返回结果，正在核对归档。",
        _ => "隔离 CAD 本次运行未完成，保留原版本。",
    };
    event(
        &tx,
        &sid,
        aid,
        record["preview_id"].as_str(),
        "progress",
        json!({"input_revision":revision,"stage":"cad_build","message":message,"cad_trace":record}),
    )?;
    tx.commit()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn timing_is_bounded_and_never_turns_a_start_into_zero_elapsed() {
        let clock = StageClock::start();
        let mut timing = clock.tool(ToolName::ReadSource, ToolStatus::Started);
        assert!(timing.validate().is_ok());
        assert_eq!(timing.elapsed_ms, None);
        timing.elapsed_ms = Some(0);
        assert!(timing.validate().is_err());
        timing.status = ToolStatus::Completed;
        assert!(timing.validate().is_ok());
        timing.elapsed_ms = Some(MAX_ELAPSED_MS + 1);
        assert!(timing.validate().is_err());
    }
}
