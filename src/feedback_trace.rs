//! Frozen, bounded correlation of one selected attempt. Never reconstruct timing.
use crate::{
    operation_trace,
    store::{Error, Result},
};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashSet};
use uuid::Uuid;

const MAX_EVENTS: usize = 64;
const MAX_BYTES: usize = 64 * 1024;
const MAX_RESUMES: usize = 8;

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Admission {
    schema: String,
    operation_id: String,
    message_id: i64,
    started_unix_ms: u64,
    elapsed_ms: u64,
    observer: String,
    scope: String,
}

fn uuid(value: &str) -> Option<String> {
    Uuid::parse_str(value).ok().map(|id| id.to_string())
}

fn revision(conn: &Connection, sid: &str, aid: &str) -> Result<Option<i64>> {
    Ok(conn
        .query_row(
            "SELECT input_revision FROM attempts WHERE id=?1 AND session_id=?2",
            params![aid, sid],
            |row| row.get(0),
        )
        .optional()?)
}

fn operation(conn: &Connection, sid: &str, selected: &str, upper: i64) -> Result<Value> {
    let mut aid = selected.to_owned();
    let mut seen = HashSet::new();
    let mut chain = Vec::new();
    loop {
        if uuid(&aid).is_none() || !seen.insert(aid.clone()) {
            break;
        }
        let Some(current_revision) = revision(conn, sid, &aid)? else {
            break;
        };
        let direct: Option<(i64,String)> = conn.query_row(
            "SELECT m.id,m.submission_id FROM conversation_source_inputs c JOIN conversation_messages m ON m.id=c.message_id WHERE c.attempt_id=?1 AND m.session_id=?2",
            params![aid,sid], |row| Ok((row.get(0)?,row.get(1)?))).optional()?;
        if let Some((message_id, submission)) = direct {
            let Some(operation_id) = uuid(&submission) else {
                break;
            };
            return Ok(
                json!({"status":"bound","operation_id":operation_id,"message_id":message_id,
                "origin_attempt_id":aid,"binding":if chain.is_empty(){"direct"}else{"explicit_resume"},
                "resume_chain":chain}),
            );
        }
        if chain.len() == MAX_RESUMES {
            break;
        }
        // A correction, a nearby event or a copied goal is not a resume edge.
        let mut statement = conn.prepare("SELECT id,payload FROM events WHERE session_id=?1 AND attempt_id=?2 AND kind='attempt_resumed' AND id<=?3 ORDER BY id LIMIT 2")?;
        let rows = statement
            .query_map(params![sid, aid, upper], |row| {
                Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?))
            })?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        if rows.len() != 1 {
            break;
        }
        let Ok(payload) = serde_json::from_str::<Value>(&rows[0].1) else {
            break;
        };
        let Some(previous) = payload["previous_attempt_id"].as_str().and_then(uuid) else {
            break;
        };
        if payload["input_revision"].as_i64() != Some(current_revision)
            || seen.contains(&previous)
            || revision(conn, sid, &previous)?.is_none_or(|value| value >= current_revision)
        {
            break;
        }
        chain.push(json!({"attempt_id":aid,"previous_attempt_id":previous,"event_id":rows[0].0}));
        aid = previous;
    }
    Ok(
        json!({"status":"not_recorded","reason":"No validated direct message or bounded explicit resume binding",
        "resume_chain":[],"max_resume_edges":MAX_RESUMES}),
    )
}

fn admission(conn: &Connection, sid: &str, operation: &Value, upper: i64) -> Result<(Value, u64)> {
    let missing = || json!({"status":"not_recorded"});
    let Some(aid) = operation["origin_attempt_id"].as_str() else {
        return Ok((missing(), 0));
    };
    let mut statement = conn.prepare("SELECT id,payload FROM events WHERE session_id=?1 AND attempt_id=?2 AND kind IN ('attempt_started','attempt_corrected','attempt_resumed') AND id<=?3 ORDER BY id LIMIT 2")?;
    let rows = statement
        .query_map(params![sid, aid, upper], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?))
        })?
        .collect::<std::result::Result<Vec<_>, _>>()?;
    if rows.len() != 1 {
        return Ok((missing(), u64::from(!rows.is_empty())));
    }
    let Ok(payload) = serde_json::from_str::<Value>(&rows[0].1) else {
        return Ok((missing(), 1));
    };
    let Some(value) = payload.get("api_acceptance") else {
        return Ok((missing(), 0));
    };
    let Ok(mut accepted) = serde_json::from_value::<Admission>(value.clone()) else {
        return Ok((missing(), 1));
    };
    let Some(operation_id) = uuid(&accepted.operation_id) else {
        return Ok((missing(), 1));
    };
    let origin_revision = revision(conn, sid, aid)?.ok_or_else(Error::missing)?;
    if accepted.schema != "api-message-admission/v1"
        || operation["operation_id"] != operation_id
        || operation["message_id"] != accepted.message_id
        || accepted.message_id <= 0
        || accepted.started_unix_ms == 0
        || accepted.elapsed_ms > 600_000
        || payload["input_revision"].as_i64() != Some(origin_revision)
        || accepted.observer != "api"
        || accepted.scope != "decoded_message_validation_to_admission_before_commit"
    {
        return Ok((missing(), 1));
    }
    accepted.operation_id = operation_id;
    Ok((
        json!({"status":"recorded","event_id":rows[0].0,"attempt_id":aid,"input_revision":origin_revision,"record":accepted}),
        0,
    ))
}

fn tool_matches(payload: &Value, kind: &str, timing: &operation_trace::ToolTiming) -> bool {
    use operation_trace::{ToolName, ToolStatus};
    match payload["stage"].as_str() {
        Some("source_tool") => {
            let Ok(observation) = serde_json::from_value::<crate::source_edit::SourceObservation>(
                payload["source_tool"].clone(),
            ) else {
                return false;
            };
            let checkpoint = matches!(
                observation,
                crate::source_edit::SourceObservation::PatchSource { .. }
            );
            matches!(timing.status, ToolStatus::Completed)
                && timing.matches_observation(&observation)
                && kind == if checkpoint { "checkpoint" } else { "progress" }
        }
        Some("cad_build") => {
            kind == "progress"
                && payload.get("source_tool").is_none()
                && matches!(timing.tool, ToolName::BuildSource)
                && matches!(timing.status, ToolStatus::Started)
        }
        _ => false,
    }
}

fn cad_coverage(records: &[Value]) -> Vec<Value> {
    let mut builds: BTreeMap<String, (bool, bool, bool)> = BTreeMap::new();
    for row in records {
        let trace = &row["cad_trace"];
        let Some(id) = trace["build_id"].as_str() else {
            continue;
        };
        let phases = builds.entry(id.into()).or_default();
        match trace["phase"].as_str() {
            Some("requested") => phases.0 = true,
            Some("finished") => phases.1 = true,
            Some("archived") => phases.2 = true,
            _ => {}
        }
    }
    builds.into_iter().map(|(id,(start,end,archive))| json!({"build_id":id,
        "request_recorded":start,"finish_recorded":end,"archive_recorded":archive,
        "interval_status":match (start,end) {(true,true)=>"recorded",(false,_)=>"start_not_recorded",_=>"end_not_recorded"}})).collect()
}

fn tool_coverage(records: &[Value]) -> Vec<Value> {
    let mut calls: BTreeMap<String, Vec<&Value>> = BTreeMap::new();
    for row in records {
        if let Some(id) = row["timing"]["call_id"].as_str() {
            calls.entry(id.into()).or_default().push(&row["timing"]);
        }
    }
    calls.into_iter().map(|(id,rows)| {
        let starts = rows.iter().filter(|row| row["status"] == "started").count();
        let ends = rows.len() - starts;
        let consistent = rows.iter().all(|row| row["tool"] == rows[0]["tool"] && row["started_unix_ms"] == rows[0]["started_unix_ms"]);
        json!({"call_id":id,"start_records":starts,"end_records":ends,"interval_status":
            if !consistent || starts>1 || ends>1 {"ambiguous_records"} else if starts==0 {"start_event_not_recorded"}
            else if ends==0 {"end_not_recorded"} else {"recorded"}})
    }).collect()
}

/// Called inside the same transaction as the fresh feedback/capture. The result
/// is serialized once; exporting an existing capture must not call this again.
pub(crate) fn collect(conn: &Connection, sid: &str, anchor: i64) -> Result<Value> {
    let (aid, input_revision): (String,i64) = conn.query_row(
        "SELECT e.attempt_id,a.input_revision FROM events e JOIN attempts a ON a.id=e.attempt_id WHERE e.id=?1 AND e.session_id=?2 AND a.session_id=?2",
        params![anchor,sid], |row| Ok((row.get(0)?,row.get(1)?))).optional()?
        .ok_or_else(|| Error::reference("Trace anchor must belong to the selected session"))?;
    if uuid(&aid).is_none() || input_revision < 0 {
        return Err(Error::reference("Invalid selected trace attempt"));
    }
    let upper: i64 = conn.query_row(
        "SELECT coalesce(max(id),0) FROM events WHERE session_id=?1",
        [sid],
        |row| row.get(0),
    )?;
    let binding = operation(conn, sid, &aid, upper)?;
    let (acceptance, invalid_acceptance) = admission(conn, sid, &binding, upper)?;
    // json_valid guards legacy malformed rows; LIKE only finds candidates and
    // never projects their raw bytes. Normal producer events are valid JSON.
    let predicate = "session_id=?1 AND attempt_id=?2 AND id<=?3 AND (CASE WHEN json_valid(payload) THEN json_type(payload,'$.tool_timing') IS NOT NULL OR json_type(payload,'$.cad_trace') IS NOT NULL ELSE payload LIKE '%\"tool_timing\"%' OR payload LIKE '%\"cad_trace\"%' END)";
    let total: u64 = conn.query_row(
        &format!("SELECT count(*) FROM events WHERE {predicate}"),
        params![sid, aid, upper],
        |row| row.get(0),
    )?;
    let mut statement = conn.prepare(&format!(
        "SELECT id,kind,payload FROM events WHERE {predicate} ORDER BY id LIMIT {MAX_EVENTS}"
    ))?;
    let mut tools = Vec::new();
    let mut cad = Vec::new();
    let mut invalid_tools = 0u64;
    let mut invalid_cad = 0u64;
    let mut invalid_payloads = 0u64;
    let mut scanned = 0u64;
    let rows = statement.query_map(params![sid, aid, upper], |row| {
        Ok((
            row.get::<_, i64>(0)?,
            row.get::<_, String>(1)?,
            row.get::<_, String>(2)?,
        ))
    })?;
    for row in rows {
        let (event_id, kind, raw) = row?;
        scanned += 1;
        let Ok(payload) = serde_json::from_str::<Value>(&raw) else {
            invalid_payloads += 1;
            continue;
        };
        if payload["input_revision"].as_i64() != Some(input_revision) {
            invalid_payloads += 1;
            continue;
        }
        if let Some(value) = payload.get("tool_timing") {
            match serde_json::from_value::<operation_trace::ToolTiming>(value.clone()) {
                Ok(timing)
                    if timing.validate().is_ok() && tool_matches(&payload, &kind, &timing) =>
                {
                    let value = serde_json::to_value(timing)?;
                    tools.push(json!({"event_id":event_id,"attempt_id":aid,"input_revision":input_revision,
                        "interval_status":if value["elapsed_ms"].is_u64(){"recorded"}else{"end_not_recorded"},"timing":value}));
                }
                _ => invalid_tools += 1,
            }
        }
        if let Some(value) = payload.get("cad_trace") {
            if let Some(trace) = operation_trace::project_cad(value)
                .filter(|_| kind == "progress" && payload["stage"] == "cad_build")
            {
                cad.push(json!({"event_id":event_id,"attempt_id":aid,"input_revision":input_revision,"cad_trace":trace}));
            } else {
                invalid_cad += 1;
            }
        }
    }
    let mut byte_omitted = false;
    loop {
        let exported: HashSet<_> = tools
            .iter()
            .chain(&cad)
            .filter_map(|row| row["event_id"].as_i64())
            .collect();
        let result = json!({"schema":"feedback-operation-trace/v1","selected_attempt_id":aid,
            "input_revision":input_revision,"cutoff_event_id":upper,"operation":binding,"api_acceptance":acceptance,
            "agent_tools":{"status":if tools.is_empty(){"not_recorded"}else{"recorded"},"observer":"agent_reported",
                "scope":"Agent-local tool execution; patch timing excludes API checkpoint acknowledgement","records":tools,"coverage":tool_coverage(&tools)},
            "cad_builds":{"status":if cad.is_empty(){"not_recorded"}else{"recorded"},"observer":"api_coordinator",
                "scope":"CAD runner request, result and cleanup; not isolated kernel timing","kernel_elapsed":"not_recorded",
                "records":cad,"coverage":cad_coverage(&cad)},
            "limits":{"trace_events":MAX_EVENTS,"trace_bytes":MAX_BYTES,"resume_edges":MAX_RESUMES},
            "counts":{"total_trace_events":total,"scanned_trace_events":scanned,"exported_trace_events":exported.len(),
                "omitted_trace_events":total.saturating_sub(exported.len() as u64),"invalid_tool_records":invalid_tools,
                "invalid_cad_records":invalid_cad,"invalid_payloads":invalid_payloads,"invalid_api_acceptance":invalid_acceptance},
            "truncated":total>scanned || byte_omitted,"timing_inference":"none","other_attempt_tool_and_cad_records":"excluded"});
        if serde_json::to_vec(&result)?.len() <= MAX_BYTES {
            return Ok(result);
        }
        let Some(last) = exported.into_iter().max() else {
            return Err(Error::invalid("Feedback trace exceeds its byte limit"));
        };
        tools.retain(|row| row["event_id"] != last);
        cad.retain(|row| row["event_id"] != last);
        byte_omitted = true;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    const SID: &str = "11111111-1111-4111-8111-111111111111";
    const OTHER: &str = "22222222-2222-4222-8222-222222222222";
    const A: &str = "33333333-3333-4333-8333-333333333333";
    const B: &str = "44444444-4444-4444-8444-444444444444";
    const C: &str = "55555555-5555-4555-8555-555555555555";
    const OP: &str = "66666666-6666-4666-8666-666666666666";
    const CALL: &str = "77777777-7777-4777-8777-777777777777";

    fn database() -> Connection {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(include_str!("schema.sql")).unwrap();
        for sid in [SID, OTHER] {
            conn.execute("INSERT INTO sessions(id,model_uid) VALUES (?1,?1)", [sid])
                .unwrap();
        }
        attempt(&conn, SID, A, 1);
        attempt(&conn, SID, B, 2);
        attempt(&conn, OTHER, C, 1);
        conn
    }
    fn attempt(conn: &Connection, sid: &str, aid: &str, revision: i64) {
        conn.execute("INSERT INTO attempts(id,session_id,input_revision,goal,workspace_path) VALUES (?1,?2,?3,'PRIVATE GOAL',?1)",params![aid,sid,revision]).unwrap();
    }
    fn event(conn: &Connection, sid: &str, aid: &str, kind: &str, payload: Value) -> i64 {
        conn.execute(
            "INSERT INTO events(session_id,attempt_id,kind,payload) VALUES (?1,?2,?3,?4)",
            params![sid, aid, kind, payload.to_string()],
        )
        .unwrap();
        conn.last_insert_rowid()
    }
    fn bind_message(conn: &Connection, aid: &str) -> i64 {
        conn.execute("INSERT INTO conversation_messages(session_id,submission_id,request_sha256,text,attachments) VALUES (?1,?2,'hash','PRIVATE MESSAGE','[]')",params![SID,OP]).unwrap();
        let id = conn.last_insert_rowid();
        conn.execute("INSERT INTO conversation_source_inputs(message_id,context,outcome,attempt_id) VALUES (?1,'{}',?2,?3)",params![id,json!({"status":"accepted","attempt_id":aid}).to_string(),aid]).unwrap();
        id
    }
    fn accepted(message: i64) -> Value {
        json!({"input_revision":1,"api_acceptance":{"schema":"api-message-admission/v1","operation_id":OP,"message_id":message,
            "started_unix_ms":123456,"elapsed_ms":12,"observer":"api","scope":"decoded_message_validation_to_admission_before_commit"}})
    }
    fn timing() -> Value {
        json!({"input_revision":1,"stage":"source_tool","source_tool":{"tool":"read_source","path":"model.py","first_line":1,"last_line":2,"sha256":"a".repeat(64)},
            "tool_timing":{"call_id":CALL,"tool":"read_source","started_unix_ms":123500,"elapsed_ms":3,"status":"completed"}})
    }
    fn cad(phase: &str) -> Value {
        json!({"input_revision":1,"stage":"cad_build","cad_trace":{"build_id":OP,"tool_call_id":CALL,"phase":phase,"started_unix_ms":123600,
            "elapsed_ms":if phase=="requested" {Value::Null}else{json!(50)},
            "runner":{"status":if phase=="requested"{"not_started"}else{"exited_success"},"container_id":null,"elapsed_ms":null},
            "cleanup_confirmed":phase!="requested","outcome":if phase=="requested"{"running"}else{"succeeded"},
            "error_code":null,"preview_id":null,"source_commit_id":null}})
    }

    #[test]
    fn legacy_has_no_fabricated_operation_or_timing() {
        let conn = database();
        let anchor = event(
            &conn,
            SID,
            A,
            "attempt_started",
            json!({"input_revision":1}),
        );
        let report = collect(&conn, SID, anchor).unwrap();
        assert_eq!(report["selected_attempt_id"], A);
        for field in ["operation", "api_acceptance", "agent_tools", "cad_builds"] {
            assert_eq!(report[field]["status"], "not_recorded");
        }
        assert_eq!(report["cad_builds"]["kernel_elapsed"], "not_recorded");
        assert!(!report.to_string().contains("PRIVATE"));
    }

    #[test]
    fn selected_attempt_only_and_invalid_metadata_never_leaks() {
        let conn = database();
        let message = bind_message(&conn, A);
        let anchor = event(&conn, SID, A, "attempt_started", accepted(message));
        let tool_event = event(&conn, SID, A, "progress", timing());
        event(&conn, SID, A, "progress", cad("requested"));
        event(&conn, SID, A, "progress", cad("finished"));
        event(&conn, SID, B, "progress", timing());
        event(&conn, OTHER, C, "progress", cad("finished"));
        let mut bad = timing();
        bad["tool_timing"]["raw"] = json!("PRIVATE RAW");
        event(&conn, SID, A, "progress", bad);
        event(
            &conn,
            SID,
            A,
            "progress",
            json!({"input_revision":1,"stage":"cad_build","cad_trace":{"path":"PRIVATE PATH"}}),
        );
        let report = collect(&conn, SID, anchor).unwrap();
        assert_eq!(report["operation"]["binding"], "direct");
        assert_eq!(report["api_acceptance"]["record"]["elapsed_ms"], 12);
        assert_eq!(
            report["agent_tools"]["records"].as_array().unwrap().len(),
            1
        );
        assert_eq!(report["agent_tools"]["records"][0]["event_id"], tool_event);
        assert_eq!(
            report["agent_tools"]["coverage"][0]["interval_status"],
            "start_event_not_recorded"
        );
        assert_eq!(
            report["cad_builds"]["coverage"][0]["interval_status"],
            "recorded"
        );
        assert_eq!(report["counts"]["total_trace_events"], 5);
        assert_eq!(report["counts"]["invalid_tool_records"], 1);
        assert_eq!(report["counts"]["invalid_cad_records"], 1);
        assert!(!report.to_string().contains("PRIVATE"));
        assert!(collect(&conn, OTHER, anchor).is_err());
    }

    #[test]
    fn resume_uses_explicit_same_session_edges_not_corrections_or_goal_text() {
        let conn = database();
        let message = bind_message(&conn, A);
        event(&conn, SID, A, "attempt_started", accepted(message));
        event(&conn, SID, A, "progress", timing());
        let anchor = event(
            &conn,
            SID,
            B,
            "attempt_resumed",
            json!({"input_revision":2,"previous_attempt_id":A}),
        );
        let report = collect(&conn, SID, anchor).unwrap();
        assert_eq!(report["operation"]["origin_attempt_id"], A);
        assert_eq!(report["operation"]["binding"], "explicit_resume");
        assert_eq!(report["operation"]["resume_chain"][0]["event_id"], anchor);
        assert_eq!(report["api_acceptance"]["status"], "recorded");
        assert_eq!(report["agent_tools"]["status"], "not_recorded");
        let conn = database();
        bind_message(&conn, A);
        let corrected = event(
            &conn,
            SID,
            B,
            "attempt_corrected",
            json!({"input_revision":2,"previous_attempt_id":A}),
        );
        assert_eq!(
            collect(&conn, SID, corrected).unwrap()["operation"]["status"],
            "not_recorded"
        );
        let foreign = event(
            &conn,
            SID,
            B,
            "attempt_resumed",
            json!({"input_revision":2,"previous_attempt_id":C}),
        );
        assert_eq!(
            collect(&conn, SID, foreign).unwrap()["operation"]["status"],
            "not_recorded"
        );
    }

    #[test]
    fn trace_window_is_independent_bounded_and_returned_bytes_do_not_change() {
        let conn = database();
        let anchor = event(
            &conn,
            SID,
            A,
            "attempt_started",
            json!({"input_revision":1}),
        );
        event(&conn, SID, A, "progress", timing());
        let frozen = serde_json::to_vec(&collect(&conn, SID, anchor).unwrap()).unwrap();
        for _ in 0..70 {
            event(&conn, SID, A, "progress", timing());
        }
        for _ in 0..210 {
            event(
                &conn,
                SID,
                B,
                "progress",
                json!({"message":"PRIVATE OTHER ATTEMPT"}),
            );
        }
        let report = collect(&conn, SID, anchor).unwrap();
        assert_eq!(report["counts"]["total_trace_events"], 71);
        assert_eq!(report["counts"]["scanned_trace_events"], 64);
        assert_eq!(report["counts"]["omitted_trace_events"], 7);
        assert_eq!(report["truncated"], true);
        assert!(serde_json::to_vec(&report).unwrap().len() <= MAX_BYTES);
        let old: Value = serde_json::from_slice(&frozen).unwrap();
        assert_eq!(old["counts"]["total_trace_events"], 1);
        assert!(
            old["cutoff_event_id"].as_i64().unwrap() < report["cutoff_event_id"].as_i64().unwrap()
        );
    }

    #[test]
    fn revision_stage_and_observation_mismatches_are_not_relabelled_as_valid() {
        let conn = database();
        let message = bind_message(&conn, A);
        let mut acceptance = accepted(message);
        acceptance["api_acceptance"]["elapsed_ms"] = json!(600_001);
        let anchor = event(&conn, SID, A, "attempt_started", acceptance);
        let mut wrong_revision = timing();
        wrong_revision["input_revision"] = json!(2);
        event(&conn, SID, A, "progress", wrong_revision);
        let mut wrong_stage = timing();
        wrong_stage["stage"] = json!("cad_build");
        event(&conn, SID, A, "progress", wrong_stage);
        let mut wrong_observation = timing();
        wrong_observation["source_tool"]["tool"] = json!("list_source");
        event(&conn, SID, A, "progress", wrong_observation);
        let mut wrong_cad = cad("requested");
        wrong_cad["stage"] = json!("source_tool");
        event(&conn, SID, A, "progress", wrong_cad);
        let report = collect(&conn, SID, anchor).unwrap();
        assert_eq!(report["api_acceptance"]["status"], "not_recorded");
        assert_eq!(report["agent_tools"]["status"], "not_recorded");
        assert_eq!(report["cad_builds"]["status"], "not_recorded");
        assert_eq!(report["counts"]["invalid_payloads"], 1);
        assert_eq!(report["counts"]["invalid_tool_records"], 2);
        assert_eq!(report["counts"]["invalid_cad_records"], 1);
        assert_eq!(report["counts"]["invalid_api_acceptance"], 1);
    }
}
