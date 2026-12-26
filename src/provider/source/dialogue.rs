//! ask is a suspension of the current managed dialogue, independent of its CAD tools.
//! The host persists the minimum receipts and restores them only after checking
//! the current grant. Never persist a source window's contents.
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
    let db = store.connection().map_err(|_| RESTART)?;
    let (message_id, context, decision, text): (i64, Value, String, String) = db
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
    if let Some(turn) = selected.previous_turn(&db, id).map_err(|_| RESTART)? {
        input["previous_turn"] = turn;
    }
    drop(db);
    if let Some(defaults) = &selected.defaults {
        input["design_defaults"] = defaults.clone();
    }
    if let Some(previous) = context["clarification_of"].as_str() {
        let saved = selected
            .answer
            .as_ref()
            .filter(|q| {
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
            "model",
            "parts",
            "geometry",
            "measurement",
            "earlier_measurements",
            "gaps",
            "read",
            "earlier_read",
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
        if input["measurement"].is_object()
            && count == old
            && input["picks"].as_array().is_some_and(|p| p.len() == 2)
        {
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
    if question.trim().is_empty() || question.len() > crate::conversation::MAX_TEXT_BYTES {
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
    // Bound the saved context by actual text, without charging extra for
    // escape sequences. Keep the entire question chain or explicitly decline.
    let text_bytes = |pair: &Value| {
        ["text", "question"]
            .into_iter()
            .filter_map(|key| pair[key].as_str())
            .map(str::len)
            .sum::<usize>()
    };
    let prior: usize = clarification["history"]
        .as_array()
        .into_iter()
        .flatten()
        .map(text_bytes)
        .sum();
    if prior + text_bytes(&clarification) > 4 * crate::conversation::MAX_TEXT_BYTES
        || clarification.to_string().len() > 1024 * 1024
    {
        return Err("这段追问已较长，请把确定的要求合成一条新消息");
    }
    let mut resume = json!({"clarification":clarification,
        "pick_count": input["picks"].as_array().map_or(0, Vec::len)});
    for k in [
        "redo",
        "model",
        "parts",
        "geometry",
        "measurement",
        "earlier_measurements",
        "gaps",
    ] {
        if let Some(v) = input.get(k) {
            resume[k] = v.clone();
        }
    }
    for key in ["read", "earlier_read"] {
        if let Some(read) = input.get(key) {
            resume[key] = json!({"path":read["path"],"first_line":read["first_line"],"last_line":read["last_line"]});
        }
    }
    Ok(Outcome::Ask(question, resume))
}

fn forget_reads(input: &mut Value) {
    if let Some(map) = input.as_object_mut() {
        map.remove("read");
        map.remove("earlier_read");
    }
}

// A second short window lets one operation span distant features without ever
// exposing the intervening source. Retain it only for the same native file.
pub(super) fn remember_read(
    project: &Project,
    input: &mut Value,
    path: &str,
    start: usize,
    end: usize,
    lines: &str,
) {
    let prior = &input["read"];
    if project.native_parameters.is_none() || path != "model.py" || prior["path"] != path {
        forget_reads(input);
    } else if prior["first_line"] != start || prior["last_line"] != end {
        if prior["first_line"]
            .as_u64()
            .is_some_and(|n| n >= start as u64)
            && prior["last_line"].as_u64().is_some_and(|n| n <= end as u64)
        {
            input.as_object_mut().unwrap().remove("earlier_read");
        } else {
            input["earlier_read"] = prior.clone();
        }
    }
    input["read"] = json!({"tool":"read_source","ok":true,"path":path,"first_line":start,"last_line":end,"lines":lines});
    project.add_lengths(&mut input["read"], lines);
}

pub(super) fn restore_reads(project: &Project, input: &mut Value) -> Plan<()> {
    if let Some(earlier) = input.get("earlier_read")
        && (project.native_parameters.is_none()
            || earlier["path"] != "model.py"
            || input["read"]["path"] != earlier["path"])
    {
        return Err(RESTART);
    }
    for key in ["earlier_read", "read"] {
        let Some(read) = input.get_mut(key) else {
            continue;
        };
        let path = read["path"].as_str().ok_or(RESTART)?;
        let start = read["first_line"].as_u64().ok_or(RESTART)? as usize;
        let end = read["last_line"].as_u64().ok_or(RESTART)? as usize;
        let file = project.files.get(path).ok_or(RESTART)?;
        let (lines, actual_end) = if project.native_parameters.is_some() && path == "model.py" {
            let (_, last, lines) = super::native_window(file, start, end, "")?.ok_or(RESTART)?;
            (lines, last)
        } else {
            super::read_excerpt(file, start, end).map_err(|_| RESTART)?
        };
        if actual_end != end {
            return Err(RESTART);
        }
        read["tool"] = json!("read_source");
        read["ok"] = json!(true);
        read["lines"] = json!(lines);
        project.add_lengths(read, &lines);
    }
    Ok(())
}
