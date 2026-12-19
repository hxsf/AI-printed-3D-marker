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
const VALUE: &str = "请只指定一个已声明的参数和带 mm 的目标绝对值，核对范围、步进和原值";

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
    NoAction,
}

pub(super) enum Decision {
    Ask(ClarificationNeed),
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

// Check numerical evidence only. The API never classifies the user's words
// or chooses a parameter by searching prose. A bare scalar needs a bound ask.
fn explicit_mm(text: &str, bound: bool) -> Option<f64> {
    let start = text.find(|c: char| c.is_ascii_digit())?;
    let prefix = text[..start].trim_end();
    if prefix.ends_with(['+', '-', '−', '＋', '－', '±', '.'])
        || prefix.chars().any(char::is_numeric)
        || (!bound && !prefix.chars().any(char::is_alphabetic))
    {
        return None;
    }
    let number = &text[start..];
    let end = number.find(|c: char| !c.is_ascii_digit() && c != '.')?;
    let suffix = number[end..].trim_start();
    let rest = suffix
        .strip_prefix("mm")
        .or_else(|| suffix.strip_prefix("毫米"))?;
    if rest.starts_with(|c: char| c.is_ascii_alphabetic()) || rest.chars().any(char::is_numeric) {
        return None;
    }
    provider_mm(&number[..end])
}

#[test]
fn one_explicit_millimetre_value_without_rounding() {
    assert_eq!(explicit_mm("厚度 5.25 毫米。", false), Some(5.25));
    assert_eq!(explicit_mm("5.00 mm", true), Some(5.0));
    for text in [
        "5 mm",
        "「5 mm」",
        "厚度 5",
        "厚度 5 cm",
        "厚度 5.001 mm",
        "厚度 5e0 mm",
        "厚度 +5 mm",
        "厚度 −5 mm",
        "厚度 ４.5 mm",
        "厚度 5 mm 或 6 mm",
        "厚度 5 mm²",
    ] {
        assert_eq!(explicit_mm(text, false), None, "{text}");
    }
}

pub(super) fn resolve(
    store: &Store,
    conn: &Connection,
    row: &Value,
    expected: &Value,
    raw: &[u8],
) -> std::result::Result<Decision, &'static str> {
    let parsed: Value = serde_json::from_slice(raw).map_err(|_| INVALID)?;
    let decision = &parsed["decision"];
    if !(decision["edit"].is_object() || decision["ask"].is_object() || decision == "no_action") {
        return Err(INVALID);
    }
    let action = serde_json::from_slice::<super::Envelope<ParameterReply>>(raw)
        .map_err(|_| INVALID)?
        .decision;
    let (actual, project, profile) = load(store, conn, row).map_err(|_| super::RESTART)?;
    if actual != *expected {
        return Err(super::RESTART);
    }
    let thickness = actual["clarification"]["need"] == "source_washer_thickness";
    match action {
        ParameterReply::NoAction => Ok(Decision::NoAction),
        ParameterReply::Ask { need } => {
            if !need.is_parameter_question()
                || (need == ClarificationNeed::SourceWasherThickness
                    && !profile.entries().iter().any(|p| p["id"] == "thickness_mm"))
            {
                return Err(INVALID);
            }
            Ok(Decision::Ask(need))
        }
        ParameterReply::Edit {
            parameter_id,
            value,
        } => {
            let value = provider_mm(value.get()).ok_or(VALUE)?;
            if (thickness && parameter_id != "thickness_mm")
                || explicit_mm(actual["text"].as_str().ok_or(VALUE)?, thickness) != Some(value)
            {
                return Err(VALUE);
            }
            let goal = profile
                .edit(ParameterEdit {
                    parameter_id,
                    value,
                })
                .map_err(|_| VALUE)?;
            project.patched_parameter(&goal).map_err(|_| VALUE)?;
            Ok(Decision::Patch(
                serde_json::to_string(&goal).map_err(|_| INVALID)?,
            ))
        }
    }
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
        Decision::Ask(need) => {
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
