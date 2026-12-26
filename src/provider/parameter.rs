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
use serde::{Deserialize, Serialize};
use serde_json::{Value, json, value::RawValue};

pub(crate) mod proposal;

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

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum Operation {
    Set,
    Increase,
    Decrease,
}

#[derive(Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Change {
    parameter_id: String,
    operation: Operation,
    unit: String,
    current_value: f64,
    operand: f64,
    target_value: f64,
}

impl Change {
    fn new(parameter_id: String, operation: Operation, current: f64, operand: f64) -> Self {
        // Both inputs are verified hundredths. Never round an unvalidated
        // decimal or use a model-reported value as the starting point.
        let ticks = |mm: f64| (mm * 100.0).round() as i32;
        let target_value = match operation {
            Operation::Set => operand,
            Operation::Increase => f64::from(ticks(current) + ticks(operand)) / 100.0,
            Operation::Decrease => f64::from(ticks(current) - ticks(operand)) / 100.0,
        };
        Self {
            parameter_id,
            operation,
            unit: "mm".into(),
            current_value: current,
            operand,
            target_value,
        }
    }

    fn edit(&self) -> ParameterEdit {
        ParameterEdit {
            parameter_id: self.parameter_id.clone(),
            value: self.target_value,
        }
    }
}

pub(super) struct Question {
    need: ClarificationNeed,
    proposal: Option<Change>,
}

pub(super) enum Decision {
    Pocket(Value),
    Reply(String),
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

enum Target {
    Washer(ProjectGoal, Profile),
    Pocket,
}

fn load(store: &Store, conn: &Connection, row: &Value) -> Result<(Value, Target)> {
    let base = row["base_preview_id"].as_str().ok_or_else(Error::missing)?;
    let source = dialogue(conn, row)?;
    let (parameters, target) =
        if let Some(pin) = crate::remote_worker::pocket::selected(conn, base)? {
            if pin["source_commit_id"] != source.source_commit_id {
                return Err(Error::missing());
            }
            let binding = crate::rect_pocket::Binding::read(&pin["inspection"]["binding"])?;
            (
                json!({"pocket_depth_mm":{"current":pin["before_mm"],
            "max": (binding.dims100[2]-101) as f64 / 100., "step":0.01}}),
                Target::Pocket,
            )
        } else {
            let (project, profile) =
                washer_base(store, conn, base, Some(&source))?.ok_or_else(Error::missing)?;
            (json!(profile.entries()), Target::Washer(project, profile))
        };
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
    let mut observation = json!({
        "session_id":sid, "input_revision":revision, "message_id":message.message_id,
        "text":source.text, "clarification":prior, "parameters":parameters,
        "target":{"base_preview_id":base, "source_commit_id":source.source_commit_id},
    });
    if prior.is_null()
        && let Target::Washer(project, _) = &target
        && project.drillable()
    {
        observation["drilling"] =
            json!({"existing":project.through_holes_mm, "remaining": project.remaining_holes()});
    }
    Ok((observation, target))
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
        name if side_label(name) => "side_mm",
        "thickness_mm" | "thickness" | "厚度" => "thickness_mm",
        "hole_diameter_mm" | "hole diameter" | "孔径" => "hole_diameter_mm",
        _ => return None,
    };
    Some((id, operation))
}

// The local shortcut accepts only complete assignments. Relative changes,
// suggestions and bare answers still need their own decision/confirmation.
pub(crate) fn local_side_target(text: &str) -> Option<f64> {
    let (prefix, value) = explicit_mm(text, false)?;
    (assignment(prefix, false) == Some(("side_mm", Operation::Set))).then_some(value)
}

fn side_label(field: &str) -> bool {
    let field = ["方垫片", "方形垫片", "正方形垫片"]
        .iter()
        .find_map(|part| field.strip_prefix(part))
        .map(|s| {
            let part = s.trim_start();
            part.strip_prefix('的').unwrap_or(part).trim_start()
        })
        .unwrap_or(field);
    matches!(field, "边长" | "外形边长" | "side_mm" | "side length")
}

fn mentions_side(text: &str) -> bool {
    ["边长", "side_mm", "side length"]
        .iter()
        .any(|s| text.contains(s))
}

// A request framed as a suggestion is not authorization to run. Require
// an identifiable side and operation even for a plan awaiting confirmation.
fn side_suggestion(prefix: &str) -> Option<Operation> {
    use Operation::*;
    let request = ["我想", "想", "希望", "请", "能否", "试试"]
        .iter()
        .find_map(|lead| prefix.strip_prefix(lead))
        .unwrap_or(prefix)
        .trim_start();
    if let Some(("side_mm", operation)) = assignment(request, false) {
        return Some(operation);
    }
    let field = request
        .strip_prefix(['把', '将'])
        .unwrap_or(request)
        .trim_start();
    [
        ("增加到", Set),
        ("减少到", Set),
        ("调到", Set),
        ("设为", Set),
        ("试试", Set),
        ("再增加", Increase),
        ("再减少", Decrease),
        ("", Set),
    ]
    .into_iter()
    .find_map(|(suffix, operation)| {
        side_label(field.strip_suffix(suffix)?.trim_end()).then_some(operation)
    })
}

fn thickness_question(observation: &Value) -> bool {
    observation["clarification"]["need"] == "source_washer_thickness"
}

fn declared<'a>(parameters: &'a [Value], id: &str) -> Option<&'a Value> {
    parameters
        .iter()
        .find(|p| p["id"] == id && p["unit"] == "mm")
}

// Only a stand-alone answer to the verified question has a single possible
// assignment. Named commands and prose still need the full parameter contract.
pub(super) fn absolute_answer(observation: &Value) -> Option<&'static str> {
    let parameters = observation.get("parameters")?.as_array()?;
    let bound = thickness_question(observation);
    let (prefix, _) = explicit_mm(observation["text"].as_str()?, bound)?;
    if !prefix.is_empty() {
        return None;
    }
    let (id, Operation::Set) = assignment(prefix, bound)? else {
        return None;
    };
    declared(parameters, id).map(|_| id)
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
    let (actual, target) = load(store, conn, row).map_err(|_| super::RESTART)?;
    if actual != *expected {
        return Err(super::RESTART);
    }
    match target {
        Target::Washer(project, profile) => {
            if let Ok(super::creation::Wire::Call { tool, arguments }) = serde_json::from_slice(raw)
            {
                if tool != "add_through_holes" || !actual["drilling"].is_object() {
                    return Err(INVALID);
                }
                return drill_patch(conn, &actual, project, &arguments);
            }
            if actual["drilling"].is_object()
                && let Ok(super::Envelope {
                    decision: super::creation::Wire::Reply { reply },
                }) = serde_json::from_slice(raw)
                && !reply.trim().is_empty()
            {
                return Ok(Decision::Reply(reply));
            }
            validate(parse_reply(raw)?, &actual, project, profile)
        }
        Target::Pocket => pocket_decision(conn, row, &actual, raw),
    }
}

// The parent and source path are owned by the API. Read the selected
// archive after load() has reverified its source Git commit and inventory.
fn drill_patch(
    conn: &Connection,
    obs: &Value,
    project: ProjectGoal,
    args: &str,
) -> std::result::Result<Decision, &'static str> {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Drill {
        holes: Vec<crate::source_project::drilling::Hole>,
    }
    let drill: Drill = serde_json::from_str(args).map_err(|_| INVALID)?;
    let evidence = super::creation::numbers(obs["text"].as_str().ok_or(INVALID)?);
    if drill
        .holes
        .iter()
        .any(|h| !evidence.contains(&((h.diameter_mm * 100.).round() as i64)))
    {
        return Err("请写明新增通孔的直径和位置，单位为毫米");
    }
    let parent = &obs["target"];
    let file: Vec<u8> = conn
        .query_row(
            "SELECT content FROM snapshot_artifacts WHERE preview_id=?1 AND name='source/model.py'",
            [parent["base_preview_id"].as_str().ok_or(INVALID)?],
            |r| r.get(0),
        )
        .map_err(|_| super::RESTART)?;
    let goal = project
        .drill(
            parent["source_commit_id"].as_str().ok_or(INVALID)?,
            std::str::from_utf8(&file).map_err(|_| super::RESTART)?,
            drill.holes,
        )
        .map_err(|_| "请核对通孔尺寸和位置，孔须在板内且不能相交或相切，附加孔总数最多 12 个")?;
    Ok(Decision::Patch(
        serde_json::to_string(&goal).map_err(|_| INVALID)?,
    ))
}

// A provider operation names only an operand. The locked archive supplies
// the parent, old depth, position, stock and all non-editable dimensions.
fn pocket_decision(
    conn: &Connection,
    row: &Value,
    obs: &Value,
    raw: &[u8],
) -> std::result::Result<Decision, &'static str> {
    use super::creation::Wire;
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Args {
        operation: String,
        value_mm: Box<RawValue>,
    }
    let args: Args = match serde_json::from_slice(raw).map_err(|_| INVALID)? {
        Wire::Reply { reply } if !reply.trim().is_empty() => return Ok(Decision::Reply(reply)),
        Wire::Call { tool, arguments } if tool == "edit_pocket_depth" => {
            serde_json::from_str(&arguments).map_err(|_| INVALID)?
        }
        _ => return Err(INVALID),
    };
    let need = match args.operation.as_str() {
        "add" => ClarificationNeed::SourcePocketIncrement,
        "set" => ClarificationNeed::SourcePocketDepth,
        _ => return Err(INVALID),
    };
    let bound = !obs["clarification"].is_null();
    let text = obs["text"].as_str().ok_or(INVALID)?.trim();
    if args.value_mm.get() == "null" {
        return Ok(Decision::Ask(Question {
            need,
            proposal: None,
        }));
    }
    const BAD: &str = "请明确给出一个毫米数值，例如「再加深 1 mm」或「槽深改到 6 mm」";
    let amount = provider_mm(args.value_mm.get()).ok_or(BAD)?;
    let (prefix, explicit) = explicit_mm(text, bound).ok_or(BAD)?;
    if explicit != amount
        || amount <= 0.
        || (prefix.is_empty() && obs["clarification"]["need"] != json!(need))
    {
        return Err(BAD);
    }
    let current = obs["parameters"]["pocket_depth_mm"]["current"]
        .as_f64()
        .ok_or(INVALID)?;
    let after = if args.operation == "add" {
        ((current * 100.).round() + (amount * 100.).round()) / 100.
    } else {
        amount
    };
    let plan = crate::remote_worker::pocket::plan(conn, row, after)
        .map_err(|_| "本次只支持加深所选盲槽，目标须比当前槽深大，底板须保留超过 1 mm")?;
    Ok(Decision::Pocket(plan))
}

fn validate(
    action: ParameterReply,
    actual: &Value,
    project: ProjectGoal,
    profile: Profile,
) -> std::result::Result<Decision, &'static str> {
    use Operation::*;
    let parameters = actual["parameters"].as_array().ok_or(VALUE)?;
    let (parameter_id, operation, operand, reported) = match action {
        ParameterReply::NoAction => return Ok(Decision::NoAction),
        ParameterReply::Ask { need } => {
            if !matches!(
                need,
                ClarificationNeed::SourceWasherParameter | ClarificationNeed::SourceWasherThickness
            ) || (need == ClarificationNeed::SourceWasherThickness
                && (declared(parameters, "thickness_mm").is_none()
                    || mentions_side(actual["text"].as_str().ok_or(VALUE)?)))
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
    let checked = checked_edit(
        actual,
        profile,
        parameter_id,
        operation,
        provider_mm(operand.get()).ok_or(VALUE)?,
        reported,
    )?;
    project
        .patched_parameter(&checked.goal)
        .map_err(|_| VALUE)?;
    if !checked.direct {
        return Ok(Decision::Ask(Question {
            need: ClarificationNeed::SourceWasherParameter,
            proposal: Some(checked.change),
        }));
    }
    Ok(Decision::Patch(
        serde_json::to_string(&checked.goal).map_err(|_| INVALID)?,
    ))
}

struct CheckedEdit {
    change: Change,
    goal: SourceGoal,
    direct: bool,
}

// The first decision and a later confirmation must satisfy the same
// independent checks against the message and the selected archive.
fn checked_edit(
    actual: &Value,
    profile: Profile,
    parameter_id: String,
    operation: Operation,
    operand: f64,
    reported: Option<f64>,
) -> std::result::Result<CheckedEdit, &'static str> {
    let parameters = actual["parameters"].as_array().ok_or(VALUE)?;
    let bound = thickness_question(actual);
    let current = declared(parameters, &parameter_id)
        .and_then(|p| p["value"].as_f64())
        .ok_or(VALUE)?;
    let (prefix, amount) =
        explicit_mm(actual["text"].as_str().ok_or(VALUE)?, bound).ok_or(VALUE)?;
    if reported.is_some_and(|v| v != current) {
        return Err(CURRENT);
    }
    if amount == 0.0 || operand != amount {
        return Err(VALUE);
    }
    let source = assignment(prefix, bound);
    if bound && parameter_id != "thickness_mm" {
        return Err(TARGET);
    }
    let intent = match source {
        None if parameter_id == "side_mm" || mentions_side(prefix) => {
            let intended = side_suggestion(prefix).ok_or(TARGET)?;
            if (prefix.ends_with("增加到") && amount < current)
                || (prefix.ends_with("减少到") && amount > current)
            {
                return Err(OPERATION);
            }
            Some(("side_mm", intended))
        }
        other => other,
    };
    if intent.is_some_and(|(id, _)| id != parameter_id) {
        return Err(TARGET);
    }
    if intent.is_some_and(|(_, op)| op != operation) {
        return Err(OPERATION);
    }
    let change = Change::new(parameter_id, operation, current, amount);
    let goal = profile.edit(change.edit()).map_err(|_| VALUE)?;
    Ok(CheckedEdit {
        change,
        goal,
        direct: source.is_some(),
    })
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
            if let Some(change) = proposal {
                proposal::freeze(conn, row, change)?;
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
        Decision::Pocket(plan) => crate::remote_worker::enqueue_pocket(
            conn,
            id,
            crate::remote_worker::pocket::EDIT,
            plan,
        )?,
        Decision::Reply(text) => {
            store::event(
                conn,
                sid,
                id,
                None,
                "progress",
                json!({"input_revision":row["input_revision"],
                "stage":"scripted_reply","message":format!("模型回复（未建模） · {text}")}),
            )?;
            store::finish_attempt(conn, id, sid, "completed")?;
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
