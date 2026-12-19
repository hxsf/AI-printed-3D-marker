//! A selected archive authorizes one declared literal, never a model-supplied patch.
use crate::{
    contract::{
        ClarificationNeed, EventInput, ParameterEdit, ProgressStage, pending_clarification,
    },
    remote_worker::washer_base,
    source_edit::SourceGoal,
    source_parameters::Profile,
    source_project::{ProjectGoal, provider_mm},
    store::{self, Error, Result, Store},
};
use rusqlite::{Connection, params};
use serde::Deserialize;
use serde_json::{Value, json, value::RawValue};

const INVALID: &str = "模型未返回有效的单参数决策";
const VALUE: &str = "请核对所选版本的参数、原值和范围，只写一个带 mm 的目标值或增减量";
const TARGET: &str = "模型选择的参数与要求不符，请核对参数名称后重新发送";
const OPERATION: &str = "模型未正确区分目标值和增减方向，请核对后用 =、+= 或 -= 写明改动";
const CURRENT: &str = "模型引用的原值与所选版本不符，请核对所选版本后重新发送";
const UNIT: &str = "模型返回的单位与参数声明不符，请用 mm 写明改动";

#[derive(Deserialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
enum ParameterReply {
    Ask {
        need: ClarificationNeed,
    },
    Edit {
        parameter_id: String,
        value: Box<RawValue>,
    },
    Adjust {
        parameter_id: String,
        operation: String,
        unit: String,
        current_value: Box<RawValue>,
        amount: Box<RawValue>,
    },
    NoAction,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Operation {
    Set,
    Increase,
    Decrease,
}

pub(super) struct Question {
    need: ClarificationNeed,
    proposal: Option<String>,
}

pub(super) enum Decision {
    Ask(Question),
    Patch(String),
    NoAction,
}

fn dialogue(conn: &Connection, row: &Value) -> Result<SourceGoal> {
    let source = row["goal"]
        .as_str()
        .and_then(SourceGoal::read)
        .ok_or_else(Error::missing)?;
    source.validate()?;
    let message = source.message.as_ref().ok_or_else(Error::missing)?;
    let (context, outcome): (String, Value) = conn.query_row(
        "SELECT i.context,i.outcome FROM conversation_source_inputs i
         JOIN conversation_messages m ON m.id=i.message_id
         WHERE i.attempt_id=?1 AND m.session_id=?2 AND m.id=?3 AND m.text=?4 AND m.attachments='[]'",
        params![row["id"].as_str(), row["session_id"].as_str(), message.message_id, source.text],
        |r| Ok((r.get(0)?, store::parse(r.get(1)?)?)),
    )?;
    let context: crate::message_source::SourceContext = serde_json::from_str(&context)?;
    if !message.attachments.is_empty()
        || context.expected_input_revision.checked_add(1) != row["input_revision"].as_i64()
        || context.base_preview_id.as_deref() != row["base_preview_id"].as_str()
        || context.source_commit_id.as_ref() != Some(&source.source_commit_id)
        || context.clarification_of.as_ref()
            != message.clarification.as_ref().map(|q| &q.attempt_id)
        || outcome
            != json!({"status":"accepted", "attempt_id":row["id"], "decision":"provider_parameter",
            "base_preview_id":row["base_preview_id"], "source_commit_id":source.source_commit_id})
    {
        return Err(Error::missing());
    }
    Ok(source)
}

// Before the API accepts a response, there is no Worker job to recover. Only
// settle our own committed planning request, never a claimed or managed build.
pub(crate) fn interrupted_edits(conn: &Connection) -> Result<Vec<(String, String, i64)>> {
    let mut query = conn.prepare(
        "SELECT a.id,s.id,a.input_revision FROM sessions s JOIN attempts a
         ON a.id=s.current_attempt_id AND a.session_id=s.id AND a.input_revision=s.input_revision
         JOIN conversation_source_inputs i ON i.attempt_id=a.id
         WHERE a.state='running' AND s.state='running' AND a.checkpoint IS NULL
           AND a.base_preview_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM previews WHERE attempt_id=a.id)
           AND NOT EXISTS (SELECT 1 FROM remote_worker_jobs WHERE attempt_id=a.id)
           AND CASE WHEN json_valid(i.outcome) THEN json_extract(i.outcome,'$.decision')='provider_parameter' END")?;
    let mut pending = Vec::new();
    let mut rows = query.query([])?;
    while let Some(r) = rows.next()? {
        let id: String = r.get(0)?;
        if dialogue(conn, &store::attempt(conn, &id)?).is_ok() {
            pending.push((id, r.get(1)?, r.get(2)?));
        }
    }
    Ok(pending)
}

fn load(store: &Store, conn: &Connection, row: &Value) -> Result<(Value, ProjectGoal, Profile)> {
    let base = row["base_preview_id"].as_str().ok_or_else(Error::missing)?;
    let source = dialogue(conn, row)?;
    let (project, profile) =
        washer_base(store, conn, base, Some(&source))?.ok_or_else(Error::missing)?;
    let message = source.message.ok_or_else(Error::missing)?;
    let revision = row["input_revision"].as_i64().ok_or_else(Error::missing)?;
    let sid = row["session_id"].as_str().ok_or_else(Error::missing)?;
    let prior = if let Some(q) = message.clarification {
        let previous = store::attempt(conn, &q.attempt_id)?;
        let origin = dialogue(conn, &previous)?;
        let original = origin.message.ok_or_else(Error::missing)?;
        if !q.need.is_parameter_question()
            || pending_clarification(&previous) != Some(q.need)
            || previous["session_id"] != sid
            || previous["base_preview_id"] != base
            || previous["input_revision"] != revision - 1
            || origin.source_commit_id != source.source_commit_id
            || origin.text.as_ref() != Some(&q.text)
            || original.message_id >= message.message_id
        {
            return Err(Error::missing());
        }
        json!({"attempt_id": q.attempt_id, "input_revision": revision-1, "message_id":original.message_id,
            "text": q.text, "question": q.need.question(), "need":q.need})
    } else {
        Value::Null
    };
    Ok((
        json!({
            "session_id":sid, "input_revision":revision, "message_id":message.message_id,
            "text":source.text, "clarification":prior, "parameters":profile.entries(),
            "target":{"base_preview_id":base, "source_commit_id":source.source_commit_id},
        }),
        project,
        profile,
    ))
}

pub(super) fn observation(store: &Store, id: &str) -> Result<Value> {
    let conn = store.connection()?;
    let row = store::attempt(&conn, id)?;
    let revision = row["input_revision"].as_i64().ok_or_else(Error::missing)?;
    store::fence(&conn, id, revision, true)?;
    Ok(load(store, &conn, &row)?.0)
}

// Keep the complete prefix as evidence. A number embedded in a longer
// instruction, with another unit, or with a sign is not a standalone operand.
fn explicit_mm(text: &str, bound: bool) -> Option<(&str, f64)> {
    let text = text.trim();
    let text = text.strip_suffix(['。', '.']).unwrap_or(text).trim_end();
    let quantity = text
        .strip_suffix("mm")
        .or_else(|| text.strip_suffix("毫米"))?
        .trim_end();
    let start = quantity.find(|c: char| c.is_ascii_digit())?;
    let prefix = quantity[..start].trim_end();
    if prefix.ends_with(['+', '-', '−', '＋', '－', '±', '.'])
        || prefix.chars().any(char::is_numeric)
        || (!bound && !prefix.chars().any(char::is_alphabetic))
    {
        return None;
    }
    Some((prefix, provider_mm(&quantity[start..])?))
}

// Verify the entire left side of a single assignment. Each label maps to
// one installed binding. Unconsumed words require explicit confirmation.
fn assignment(prefix: &str, bound: bool) -> Option<(&'static str, Operation)> {
    use Operation::*;
    if prefix.is_empty() && bound {
        return Some(("thickness_mm", Set));
    }
    let prefix = prefix
        .strip_prefix(['把', '将'])
        .unwrap_or(prefix)
        .trim_start();
    let (field, operation) = [
        ("", "+=", Increase),
        ("", "-=", Decrease),
        ("", "=", Set),
        ("", "改为", Set),
        ("", "改到", Set),
        ("", "改成", Set),
        ("", "增加", Increase),
        ("", "减少", Decrease),
        ("set ", " to", Set),
        ("increase ", " by", Increase),
        ("decrease ", " by", Decrease),
    ]
    .into_iter()
    .find_map(|(before, after, op)| {
        Some((prefix.strip_prefix(before)?.strip_suffix(after)?.trim(), op))
    })?;
    let id = match field {
        "thickness_mm" | "thickness" | "厚度" => "thickness_mm",
        "hole_diameter_mm" | "hole diameter" | "孔径" => "hole_diameter_mm",
        _ => return None,
    };
    Some((id, operation))
}

fn parse_reply(raw: &[u8]) -> std::result::Result<ParameterReply, &'static str> {
    let parsed: Value = serde_json::from_slice(raw).map_err(|_| INVALID)?;
    let decision = &parsed["decision"];
    if !(decision["edit"].is_object()
        || decision["adjust"].is_object()
        || decision["ask"].is_object()
        || decision == "no_action")
    {
        return Err(INVALID);
    }
    Ok(
        serde_json::from_slice::<super::Envelope<ParameterReply>>(raw)
            .map_err(|_| INVALID)?
            .decision,
    )
}

pub(super) fn resolve(
    store: &Store,
    conn: &Connection,
    row: &Value,
    expected: &Value,
    raw: &[u8],
) -> std::result::Result<Decision, &'static str> {
    let action = parse_reply(raw)?;
    let (actual, project, profile) = load(store, conn, row).map_err(|_| super::RESTART)?;
    if actual != *expected {
        return Err(super::RESTART);
    }
    validate(action, &actual, project, profile)
}

fn validate(
    action: ParameterReply,
    actual: &Value,
    project: ProjectGoal,
    profile: Profile,
) -> std::result::Result<Decision, &'static str> {
    use Operation::*;
    let parameters = actual["parameters"].as_array().ok_or(VALUE)?;
    let declared = |id: &str| {
        parameters
            .iter()
            .find(|p| p["id"] == id && p["unit"] == "mm")
    };
    let bound = actual["clarification"]["need"] == "source_washer_thickness";
    let (parameter_id, operation, operand, reported) = match action {
        ParameterReply::NoAction => return Ok(Decision::NoAction),
        ParameterReply::Ask { need } => {
            if !need.is_parameter_question()
                || (need == ClarificationNeed::SourceWasherThickness
                    && declared("thickness_mm").is_none())
            {
                return Err(INVALID);
            }
            return Ok(Decision::Ask(Question {
                need,
                proposal: None,
            }));
        }
        // The original edit contract is always an absolute value in the
        // declared unit. Never reinterpret such a reply as an offset.
        ParameterReply::Edit {
            parameter_id,
            value,
        } => (parameter_id, Set, value, None),
        ParameterReply::Adjust {
            parameter_id,
            operation,
            unit,
            current_value,
            amount,
        } => {
            let operation = match operation.as_str() {
                "increase" => Increase,
                "decrease" => Decrease,
                _ => return Err(INVALID),
            };
            if unit != "mm" {
                return Err(UNIT);
            }
            (
                parameter_id,
                operation,
                amount,
                Some(provider_mm(current_value.get()).ok_or(VALUE)?),
            )
        }
    };
    let current = declared(&parameter_id)
        .and_then(|p| p["value"].as_f64())
        .ok_or(VALUE)?;
    let (prefix, amount) =
        explicit_mm(actual["text"].as_str().ok_or(VALUE)?, bound).ok_or(VALUE)?;
    if reported.is_some_and(|v| v != current) {
        return Err(CURRENT);
    }
    if amount == 0.0 || provider_mm(operand.get()) != Some(amount) {
        return Err(VALUE);
    }
    let source = assignment(prefix, bound);
    if (bound && parameter_id != "thickness_mm") || source.is_some_and(|(id, _)| id != parameter_id)
    {
        return Err(TARGET);
    }
    if source.is_some_and(|(_, op)| op != operation) {
        return Err(OPERATION);
    }

    // Both numbers are already verified hundredths (the installed recipe
    // and provider_mm). Recover their ticks before arithmetic, never round
    // an unvalidated decimal or use the provider's value as the base.
    let ticks = |mm: f64| (mm * 100.0).round() as i32;
    let value = match operation {
        Set => amount,
        Increase => f64::from(ticks(current) + ticks(amount)) / 100.0,
        Decrease => f64::from(ticks(current) - ticks(amount)) / 100.0,
    };
    let goal = profile
        .edit(ParameterEdit {
            parameter_id: parameter_id.clone(),
            value,
        })
        .map_err(|_| VALUE)?;
    project.patched_parameter(&goal).map_err(|_| VALUE)?;
    if source.is_none() {
        // Only a validated ID and numeric values enter the suggestion.
        // A fresh, independently checked assignment is required to proceed.
        let change = match operation {
            Set => format!("改为 {value} mm"),
            Increase => format!("增加 {amount} mm 至 {value} mm"),
            Decrease => format!("减少 {amount} mm 至 {value} mm"),
        };
        let proposal = format!(
            "未能核对完整要求，尚未排队。模型建议只改 {parameter_id}，从 {current} mm {change}。如同意，请回复「{parameter_id} = {value} mm」。"
        );
        return Ok(Decision::Ask(Question {
            need: ClarificationNeed::SourceWasherParameter,
            proposal: Some(proposal),
        }));
    }
    Ok(Decision::Patch(
        serde_json::to_string(&goal).map_err(|_| INVALID)?,
    ))
}

pub(super) fn apply(
    store: &Store,
    conn: &Connection,
    row: &Value,
    decision: Decision,
) -> Result<()> {
    let id = row["id"].as_str().ok_or_else(Error::missing)?;
    let sid = row["session_id"].as_str().ok_or_else(Error::missing)?;
    match decision {
        Decision::Ask(Question { need, proposal }) => {
            if let Some(message) = proposal {
                store::event(
                    conn,
                    sid,
                    id,
                    None,
                    "progress",
                    json!({
                        "input_revision": row["input_revision"], "stage": "scripted_reply", "message": message
                    }),
                )?;
            }
            store.append_event_in(
                conn,
                id,
                EventInput {
                    input_revision: row["input_revision"].as_i64().ok_or_else(Error::missing)?,
                    stage: Some(ProgressStage::ScriptedReply),
                    message: need.question().into(),
                    clarification: Some(need),
                    preview_id: None,
                    source_tool: None,
                    tool_timing: None,
                },
            )?;
        }
        Decision::Patch(goal) => {
            // Resolve the provisional dialogue once, in the same fenced transaction
            // as the job. The immutable message and its selected target stay intact.
            if conn.execute(
                "UPDATE attempts SET goal=?1 WHERE id=?2 AND goal=?3 AND checkpoint IS NULL
                 AND NOT EXISTS (SELECT 1 FROM remote_worker_jobs WHERE attempt_id=?2)",
                params![goal, id, row["goal"].as_str()],
            )? != 1
            {
                return Err(Error::invalid("参数决策已失效"));
            }
            conn.execute(
                "INSERT INTO remote_worker_jobs(attempt_id,kind) VALUES (?1,'washer_hole')",
                [id],
            )?;
        }
        Decision::NoAction => store::finish_attempt(conn, id, sid, "completed")?,
    }
    Ok(())
}

#[cfg(test)]
mod tests;
