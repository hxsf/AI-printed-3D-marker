//! ask is a suspension of the current managed dialogue, independent of its CAD tools.
//! The host persists the minimum receipts and restores them only after checking
//! the current grant. Never persist a source window's contents.
use super::{INVALID, Outcome, RESTART, Selection, Store};
use crate::{provider::Question, source_edit::Picks};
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
            "read_positions",
        ] {
            if let Some(v) = saved.get(key) {
                input[key] = v.clone();
            }
        }
        if let Some(proposed) = saved.get("edit_scope") {
            // The checkbox is the grant. Never infer consent from prose, or
            // carry it through a later question or onto a different revision.
            if input["_scope"] != true {
                return Err(RESTART);
            }
            if context["approved_scope"] == *proposed {
                input["approved_scope"] = proposed.clone();
                input.as_object_mut().unwrap().remove("edit_blocked");
            } else if context["approved_scope"].is_null() {
                input["unapproved_scope"] = proposed.clone();
                input["edit_blocked"] =
                    json!("Scope not approved. Clarify or propose a revised scope. Do not edit.");
            } else {
                return Err(RESTART);
            }
            input.as_object_mut().unwrap().remove("choose_target");
        } else if context.get("approved_scope").is_some() {
            return Err(RESTART);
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
    edit_scope: Option<ScopeRequest>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ScopeRequest {
    parts: Vec<usize>,
    add: Vec<String>,
}

pub(super) fn pause(arguments: &str, input: &Value, picks: Option<&Picks>) -> Plan<Outcome> {
    let Ask {
        question,
        edit_scope,
    } = serde_json::from_str(arguments).map_err(|_| INVALID)?;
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
    if let Some(scope) = edit_scope {
        if input["_scope"] != true || !input["model"]["parts"].is_array() {
            return Err(INVALID);
        }
        resume["edit_scope"] = json!(
            picks
                .ok_or(INVALID)?
                .proposed_scope(scope.parts, scope.add)
                .map_err(|_| INVALID)?
        );
    }
    // The API appends only positions from its own live read receipts.
    Ok(Outcome::Ask(question, resume))
}
