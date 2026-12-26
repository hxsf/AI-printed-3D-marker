//! ask is a suspension of the current managed dialogue, independent of its CAD tools.
//! SQLite binds the question to the attempt. Only the same in-memory provider
//! generation may see its short history and receipts. Never retain source bytes here.
use super::{INVALID, Outcome, Project, RESTART, Selection, Store};
use crate::provider::Question;
use rusqlite::params;
use serde::Deserialize;
use serde_json::{Value, json};

type Plan<T> = std::result::Result<T, &'static str>;

pub(super) fn open(
    store: &Store,
    row: &Value,
    selected: &Selection,
    input: &mut Value,
) -> Plan<Question> {
    let id = row["id"].as_str().ok_or(RESTART)?;
    let sid = row["session_id"].as_str().ok_or(RESTART)?;
    let revision = row["input_revision"].as_i64().ok_or(RESTART)?;
    let (message_id, context, decision, text): (i64, Value, String, String) = store
        .connection()
        .map_err(|_| RESTART)?
        .query_row(
            "SELECT i.message_id,i.context,json_extract(i.outcome,'$.decision'),m.text
         FROM conversation_source_inputs i JOIN conversation_messages m ON m.id=i.message_id
         WHERE i.attempt_id=?1 AND m.session_id=?2",
            params![id, sid],
            |r| {
                Ok((
                    r.get(0)?,
                    crate::store::parse(r.get(1)?)?,
                    r.get(2)?,
                    r.get(3)?,
                ))
            },
        )
        .map_err(|_| RESTART)?;
    let target = json!([
        decision,
        row["base_preview_id"],
        context["source_commit_id"]
    ]);
    if input.get("text").is_some_and(|v| v != &text) {
        return Err(RESTART);
    }
    input["text"] = json!(text);
    let db = store.connection().map_err(|_| RESTART)?;
    if let Some(turn) = selected.previous_turn(&db, id).map_err(|_| RESTART)? {
        input["previous_turn"] = turn;
    }
    drop(db);
    if let Some(defaults) = &selected.defaults {
        input["design_defaults"] = defaults.clone();
    }
    if let Some(previous) = context["clarification_of"].as_str() {
        let state = selected.config.lock().unwrap();
        let config = state
            .as_ref()
            .filter(|c| c.version == selected.version)
            .ok_or(RESTART)?;
        let saved = config
            .pending
            .iter()
            .find(|q| {
                q.session_id == sid
                    && q.attempt_id == previous
                    && q.target == target
                    && q.message_id < message_id
                    && q.revision.checked_add(1) == Some(revision)
            })
            .and_then(|q| q.resume.as_ref())
            .ok_or(RESTART)?;
        // Recompute capabilities from the live archive. Only the past evidence travels.
        for key in [
            "clarification",
            "redo",
            "geometry",
            "measurement",
            "gaps",
            "read",
        ] {
            if let Some(v) = saved.get(key) {
                input[key] = v.clone();
            }
        }
        // A user can answer just by adding a face. Preserve the old numbering
        // and distinguish newly indicated geometry from earlier references.
        let old = saved["pick_count"].as_u64().ok_or(RESTART)? as usize;
        let count = input["picks"].as_array().map_or(0, Vec::len);
        if old > count {
            return Err(RESTART);
        }
        if count > old {
            input["added_picks"] = json!(((old + 1)..=count).collect::<Vec<_>>());
        }
        // Reuse a previous pair. A newly indicated part can require a new pair.
        if input["measurement"].is_object() && count == old {
            input.as_object_mut().unwrap().remove("can_measure");
        }
    }
    Ok(Question {
        session_id: sid.into(),
        target,
        attempt_id: id.into(),
        revision,
        message_id,
        resume: None,
    })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Ask {
    question: String,
}

pub(super) fn pause(arguments: &str, input: &Value) -> Plan<Outcome> {
    let Ask { question } = serde_json::from_str(arguments).map_err(|_| INVALID)?;
    if question.trim().is_empty() || question.len() > 512 {
        return Err(INVALID);
    }
    let mut clarification = json!({"text":input["text"],"question":question});
    if let Some(added) = input.get("added_picks") {
        clarification["added_picks"] = added.clone();
    }
    if let Some(mut prior) = input["clarification"].as_object().cloned() {
        let mut history = prior.remove("history").unwrap_or_else(|| json!([]));
        history
            .as_array_mut()
            .ok_or(INVALID)?
            .push(Value::Object(prior));
        clarification["history"] = history;
    }
    // Limit the actual accumulated context rather than assigning a step number
    // to ask. Each new user message still has its own bounded tool budget.
    if clarification.to_string().len() > 8192 {
        return Err("这段追问已较长，请把确定的要求合成一条新消息");
    }
    let mut resume = json!({"clarification":clarification,
        "pick_count": input["picks"].as_array().map_or(0, Vec::len)});
    for k in ["redo", "geometry", "measurement", "gaps"] {
        if let Some(v) = input.get(k) {
            resume[k] = v.clone();
        }
    }
    if let Some(read) = input.get("read") {
        resume["read"] = json!({"path":read["path"],"first_line":read["first_line"],"last_line":read["last_line"]});
    }
    Ok(Outcome::Ask(question, resume))
}

pub(super) fn restore_read(project: &Project, input: &mut Value) -> Plan<Option<(String, String)>> {
    let Some(read) = input.get_mut("read") else {
        return Ok(None);
    };
    let path = read["path"].as_str().ok_or(RESTART)?.to_owned();
    let start = read["first_line"].as_u64().ok_or(RESTART)? as usize;
    let end = read["last_line"].as_u64().ok_or(RESTART)? as usize;
    let file = project.files.get(&path).ok_or(RESTART)?;
    let lines = if project.native_parameters.is_some() && path == "model.py" {
        let (_, _, lines) = super::native_window(file, start, end, "")?.ok_or(RESTART)?;
        lines
    } else {
        super::read_excerpt(file, start, end)
            .map_err(|_| RESTART)?
            .0
    };
    read["tool"] = json!("read_source");
    read["ok"] = json!(true);
    read["lines"] = json!(lines);
    project.add_lengths(read, &lines);
    Ok(Some((path, lines)))
}
