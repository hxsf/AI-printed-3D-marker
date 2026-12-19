//! Admission of a frozen conversation message to the existing source tool loop.
//! Attachments are evidence from their original versions, never an inferred edit target.
use crate::{
    contract::{StartAttempt, pending_clarification},
    source_edit::{COMMAND, SourceEvidence, SourceGoal, SourceMessage, SourceMessageClarification},
    source_git::source_commit,
    store::{Error, Result, Store, attempt, parse, session},
};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SourceContext {
    pub base_preview_id: Option<String>,
    pub source_commit_id: Option<String>,
    pub expected_input_revision: i64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub clarification_of: Option<String>,
}

pub(crate) fn decorate(conn: &Connection, mut record: Value) -> Result<Value> {
    let row = conn
        .query_row(
            "SELECT context,outcome FROM conversation_source_inputs WHERE message_id=?1",
            [record["id"].as_i64().ok_or_else(Error::missing)?],
            |row| Ok((parse(row.get(0)?)?, parse(row.get(1)?)?)),
        )
        .optional()?;
    if let Some((context, outcome)) = row {
        // Older HTTP clients did not send a target context. Keep their receipt
        // shape while retaining the private immutable dispatch for supervision.
        if !context.is_null() {
            record["source_context"] = context;
            record["source_dispatch"] = outcome;
        }
    }
    Ok(record)
}

// This is an explicit local policy, not a classifier for arbitrary conversation.
fn modelling_request(text: &str, answering: bool) -> bool {
    let text = text.trim().trim_end_matches(['。', '.']);
    let command = text.trim_start_matches(['把', '将']);
    crate::source_scope::strip_bore_scope(text).is_some()
        || matches!(text, "四个都改" | "只改这个" | "只改这个孔")
        || text.starts_with("只改这个孔，")
        || text.starts_with("只改这个，")
        || ["开口半径改为", "通孔半径改为"]
            .iter()
            .any(|prefix| command.starts_with(prefix))
        || matches!(text, "请修改标注的模型" | "请调整标注处" | "请把孔改一下")
        || (answering
            && text
                .strip_suffix("mm")
                .is_some_and(|value| value.trim().parse::<f64>().is_ok_and(f64::is_finite)))
}

fn evidence(conn: &Connection, attachments: &[Value]) -> Result<Vec<SourceEvidence>> {
    attachments
        .iter()
        .map(|attachment| {
            let id = attachment["preview_id"]
                .as_str()
                .ok_or_else(Error::missing)?;
            let identity = conn
                .query_row(
                    "SELECT cad_identity FROM preview_snapshots WHERE preview_id=?1",
                    [id],
                    |row| parse(row.get(0)?),
                )
                .optional()?;
            Ok(SourceEvidence {
                attachment: attachment.clone(),
                source_commit_id: source_commit(conn, id)?,
                cad_identity: identity,
            })
        })
        .collect()
}

fn goal(
    conn: &Connection,
    sid: &str,
    record: &Value,
    context: &SourceContext,
    require_annotation: bool,
) -> Result<(StartAttempt, SourceGoal)> {
    let base = context
        .base_preview_id
        .as_deref()
        .filter(|id| !id.is_empty())
        .ok_or_else(|| {
            Error::new(
                422,
                "source_target_required",
                "请先明确选择一个已归档模型版本，再发送建模要求。",
            )
        })?;
    let owned: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM previews WHERE id=?1 AND session_id=?2)",
        params![base, sid],
        |row| row.get(0),
    )?;
    if !owned {
        return Err(Error::reference(
            "Source target must belong to this session",
        ));
    }
    let commit = source_commit(conn, base)?
        .ok_or_else(|| Error::new(422, "source_unavailable", "所选版本没有可核验的归档源码。"))?;
    if context.source_commit_id.as_deref() != Some(&commit) {
        return Err(Error::new(
            422,
            "source_target_mismatch",
            "所选模型与冻结的源码提交不匹配，请重新选择版本。",
        ));
    }
    let current = session(conn, sid)?;
    let clarification = context
        .clarification_of
        .as_deref()
        .map(|id| {
            let prior = attempt(conn, id)?;
            let prior_goal = prior["goal"].as_str().and_then(SourceGoal::read);
            let need = pending_clarification(&prior).filter(|need| need.is_source());
            if current["current_attempt_id"] != id
                || prior["session_id"] != sid
                || prior["base_preview_id"] != base
                || need.is_none()
                || prior_goal
                    .as_ref()
                    .is_none_or(|goal| goal.source_commit_id != commit || goal.message.is_none())
            {
                return Err(Error::new(
                    409,
                    "source_clarification_stale",
                    "追问已过期或属于另一源码版本，请重新说明建模要求。",
                ));
            }
            let previous = prior_goal.ok_or_else(Error::missing)?;
            let mut text = previous.text.ok_or_else(Error::missing)?;
            if !need.is_some_and(crate::contract::ClarificationNeed::is_parameter_question)
                && text
                    .trim()
                    .trim_end_matches(['。', '.'])
                    .strip_suffix("mm")
                    .is_some_and(|value| value.trim().parse::<f64>().is_ok_and(f64::is_finite))
                && let Some(original) = previous.message.and_then(|message| message.clarification)
                && Some(original.need) == need
            {
                text = original.text;
            }
            Ok(SourceMessageClarification {
                attempt_id: id.into(),
                need: need.unwrap(),
                text,
            })
        })
        .transpose()?;
    let attachments = record["attachments"]
        .as_array()
        .ok_or_else(Error::missing)?;
    if require_annotation
        && clarification.is_none()
        && !attachments
            .iter()
            .any(|item| item["source"]["kind"] == "annotation")
    {
        return Err(Error::new(
            422,
            "source_reference_required",
            "首条标注建模要求需要至少一个已勾选的模型标注。",
        ));
    }
    let source = SourceGoal {
        command: COMMAND.into(),
        source_commit_id: commit,
        edits: Vec::new(),
        text: Some(record["text"].as_str().ok_or_else(Error::missing)?.into()),
        parameter: None,
        message: Some(SourceMessage {
            message_id: record["id"].as_i64().ok_or_else(Error::missing)?,
            attachments: evidence(conn, attachments)?,
            clarification,
        }),
    };
    source.validate()?;
    let input = StartAttempt {
        expected_input_revision: context.expected_input_revision,
        base_preview_id: Some(base.into()),
        goal: serde_json::to_string(&source)?,
    };
    Ok((input, source))
}

pub(crate) fn accept(
    store: &Store,
    conn: &Connection,
    sid: &str,
    record: &Value,
    context: &SourceContext,
    admission: crate::conversation::MessageAdmission,
    remote: Option<&crate::remote_worker::RemoteMode>,
) -> Result<()> {
    let text = record["text"].as_str().unwrap_or("");
    let answering = context.clarification_of.is_some();
    let request = modelling_request(text, answering);
    let tagged = record["attachments"]
        .as_array()
        .is_some_and(|items| !items.is_empty());
    let online = remote.is_some()
        && admission.source_enabled
        && !tagged
        && context.base_preview_id.is_some()
        && text.len() <= 2048;
    let hole = remote
        .filter(|_| context.base_preview_id.is_some())
        .and_then(|mode| {
            use crate::remote_worker::HoleRequest;
            let hole = HoleRequest::from_text(text, answering, tagged)?;
            Some(match (hole, mode.initial_decision.as_deref()) {
                (HoleRequest::Diameter(mm), Some(program)) if request && tagged => {
                    HoleRequest::Offline(program, mm)
                }
                (hole, _) => hole,
            })
        });
    let initial = if admission.initial_enabled {
        initial_message(store, conn, sid, record, Some(context), admission.blocked)?
    } else {
        None
    };
    let (outcome, attempt_id) = if let Some(accepted) = initial {
        let id = accepted["id"]
            .as_str()
            .ok_or_else(Error::missing)?
            .to_owned();
        (
            json!({"status":"accepted", "attempt_id":id,
            "base_preview_id":null, "source_commit_id":null}),
            Some(id),
        )
    } else if hole.is_some() || online {
        let (input, source) = goal(conn, sid, record, context, false)?;
        let prior = source
            .message
            .as_ref()
            .and_then(|m| m.clarification.as_ref());
        let answering_provider = prior.is_some_and(|q| q.need.is_parameter_question());
        let base = input
            .base_preview_id
            .as_deref()
            .ok_or_else(Error::missing)?;
        let selected = crate::remote_worker::washer_base(store, conn, base, Some(&source))?;
        // The composer also links new commands to the pending question.
        // Only a named diameter with units stands alone. A scalar stays
        // bound to the question even when this tab has no model access.
        let local = hole.filter(|h| !answering_provider || h.is_diameter_command());
        match (selected, local) {
            (Some((project, _)), Some(hole)) => {
                let id = crate::remote_worker::accept_hole(
                    store, conn, sid, input, source, project, hole,
                )?;
                (
                    json!({"status":"accepted","attempt_id":id,"base_preview_id":context.base_preview_id,"source_commit_id":context.source_commit_id}),
                    Some(id),
                )
            }
            (Some(_), None) if online && (prior.is_none() || answering_provider) => {
                if admission.blocked {
                    return Err(Error::new(409, "agent_busy", "请等待当前任务结束。"));
                }
                let accepted = store.start_attempt_in(conn, sid, input, true)?;
                let id = accepted["id"]
                    .as_str()
                    .ok_or_else(Error::missing)?
                    .to_owned();
                (
                    json!({"status":"accepted", "attempt_id":id, "decision":"provider_parameter",
                    "base_preview_id":context.base_preview_id, "source_commit_id":context.source_commit_id}),
                    Some(id),
                )
            }
            _ => (json!({"status":"no_action"}), None),
        }
    } else if remote.is_some() || !admission.source_enabled {
        (json!({"status":"disabled"}), None)
    } else if !request {
        (json!({"status":"no_action"}), None)
    } else {
        if admission.busy {
            return Err(Error::new(
                409,
                "agent_busy",
                "Agent 正在执行或清理，请稍后重发。",
            ));
        }
        let (input, source) = goal(conn, sid, record, context, true)?;
        let accepted = store.start_attempt_in(conn, sid, input, true)?;
        let id = accepted["id"]
            .as_str()
            .ok_or_else(Error::missing)?
            .to_owned();
        (
            json!({"status":"accepted", "attempt_id":id,
            "base_preview_id":accepted["base_preview_id"], "source_commit_id":source.source_commit_id}),
            Some(id),
        )
    };
    conn.execute(
        "INSERT INTO conversation_source_inputs(message_id,context,outcome,attempt_id) VALUES (?1,?2,?3,?4)",
        params![record["id"].as_i64(), serde_json::to_string(context)?, outcome.to_string(), attempt_id],
    )?;
    Ok(())
}

// Only targetless, attachment-free messages in a genuinely empty session
// enter the explicitly configured initial planner. Evidence is never discarded.
fn empty_initial_target(
    conn: &Connection,
    sid: &str,
    record: &Value,
    context: Option<&SourceContext>,
) -> Result<bool> {
    if record["text"]
        .as_str()
        .is_none_or(|text| text.trim().is_empty())
        || record["attachments"]
            .as_array()
            .is_none_or(|items| !items.is_empty())
        || context.is_some_and(|context| {
            context.base_preview_id.is_some() || context.source_commit_id.is_some()
        })
    {
        return Ok(false);
    }
    let current = session(conn, sid)?;
    let has_previews: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM previews WHERE session_id=?1)
             OR EXISTS(SELECT 1 FROM project_sessions m JOIN projects p USING(project_id)
                       WHERE m.session_id=?1 AND json_extract(p.start,'$.kind')='archive')",
        [sid],
        |row| row.get(0),
    )?;
    if has_previews || !current["current_preview_id"].is_null() {
        return Ok(false);
    }
    if let Some(id) = current["current_attempt_id"].as_str() {
        let prior = attempt(conn, id)?;
        if prior["goal"]
            .as_str()
            .and_then(crate::project_dialogue::ProjectDialogue::read)
            .is_none()
            && (current["state"] == "running" || pending_clarification(&prior).is_some())
        {
            return Ok(false);
        }
    }
    Ok(true)
}

fn initial_message(
    store: &Store,
    conn: &Connection,
    sid: &str,
    record: &Value,
    context: Option<&SourceContext>,
    blocked: bool,
) -> Result<Option<Value>> {
    if !empty_initial_target(conn, sid, record, context)? {
        return Ok(None);
    }
    let current = session(conn, sid)?;
    if let Some(context) = context {
        if current["input_revision"].as_i64() != Some(context.expected_input_revision) {
            return Err(Error::new(
                409,
                "revision_conflict",
                "Read the session again before starting another attempt",
            ));
        }
        if let Some(id) = &context.clarification_of {
            let prior = attempt(conn, id)?;
            if current["current_attempt_id"] != *id
                || prior["session_id"] != sid
                || prior["goal"]
                    .as_str()
                    .and_then(crate::project_dialogue::ProjectDialogue::read)
                    .is_none()
                || !pending_clarification(&prior)
                    .is_some_and(crate::contract::ClarificationNeed::is_initial_project)
            {
                return Err(Error::new(
                    409,
                    "source_clarification_stale",
                    "Initial project clarification belongs to another attempt",
                ));
            }
        }
    }
    store.enqueue_initial_message(
        conn,
        sid,
        record["id"].as_i64().ok_or_else(Error::missing)?,
        blocked,
    )
}

pub(crate) fn accept_legacy_initial(
    store: &Store,
    conn: &Connection,
    sid: &str,
    record: &Value,
    blocked: bool,
) -> Result<()> {
    if let Some(accepted) = initial_message(store, conn, sid, record, None, blocked)? {
        let id = accepted["id"].as_str().ok_or_else(Error::missing)?;
        conn.execute("INSERT INTO conversation_source_inputs(message_id,context,outcome,attempt_id) VALUES (?1,'null',?2,?3)",
            params![record["id"].as_i64(), json!({"status":"accepted","attempt_id":id}).to_string(), id])?;
    }
    Ok(())
}

pub(crate) fn dispatched_attempt(store: &Store, record: &Value) -> Result<Option<String>> {
    let conn = store.connection()?;
    Ok(conn.query_row("SELECT s.attempt_id FROM conversation_source_inputs s JOIN conversation_messages m ON m.id=s.message_id WHERE m.id=?1 AND m.session_id=?2",
        params![record["id"].as_i64(), record["session_id"].as_str()], |row| row.get(0)).optional()?.flatten())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn admission_requires_explicit_modelling_or_bound_answer() {
        for text in [
            "你好",
            "谢谢",
            "这个孔怎么样",
            "1.9 mm",
            "今天有 12 mm 雨",
            "",
        ] {
            assert!(!modelling_request(text, false));
        }
        assert!(modelling_request("通孔半径改为", false));
        assert!(modelling_request("四个都改，通孔半径改为 1.9 mm", false));
        assert!(modelling_request("只改这个", false));
        assert!(modelling_request("只改这个孔，通孔半径改为 1.9 mm", false));
        assert!(modelling_request("请调整标注处", false));
        assert!(modelling_request("1.9 mm", true));
        assert!(!modelling_request("谢谢", true));
        assert!(!modelling_request("NaN mm", true));
    }
}
